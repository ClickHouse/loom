"""Pass B: every occurrence of the old name becomes an edit, an unresolved site with its
cause, a mention, or nothing. Python sources are parsed; the roles only a JavaScript
parse writes are tested on hand-built facts."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import replace
from typing import Any

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.bind import Placement, Sites, bind, foreign_bases, place
from server.code.domain.rename.facts import (
    FileFacts,
    Occ,
    Scope,
    Variable,
    failed_facts,
    file_facts,
)
from server.code.domain.rename.index_facts import Def, EdgeHit, Family, IndexFacts
from server.code.domain.rename.limits import MAX_FOLLOW, MAX_RECEIVER_ROOTS, MAX_SAME_NAME_DEFS
from server.code.domain.rename.modules import ModuleSet, module_set, resolver

pytest.importorskip("tree_sitter_python")

FOO = Def("pkg.models::Foo", "Foo", "class", "pkg/models.py", 1, 2, ("t",))
OTHER_FOO = Def("other::Foo", "Foo", "class", "other.py", 1, 1, ("o",))
MODELS = "class Foo:\n    pass\n"
USES_MODELS = {"app/use.py": frozenset({"pkg/models.py"})}


def _parse(files: Mapping[str, str], names: tuple[str, ...]) -> dict[str, FileFacts]:
    out = {}
    for path, source in files.items():
        data = source.encode()
        tree = parser_for("python").parse(data)
        out[path] = file_facts(path, "blob", "python", data, tree, names)
    return out


def _ix(target: Def, **kw: object) -> IndexFacts:
    base = IndexFacts((target,), (target,), (), {}, {}, {}, frozenset(), frozenset(), None, ())
    return replace(base, **kw)  # type: ignore[arg-type]


def _labels(sites: Sites) -> dict[tuple[str, int], str]:
    """(path, line) -> what its occurrences became: `edit`, a cause, or `mention`."""
    out: dict[tuple[str, int], set[str]] = {}
    for path, edits in sites.edits.items():
        for line, *_ in edits:
            out.setdefault((path, line), set()).add("edit")
    for path, line, cause in sites.unresolved:
        out.setdefault((path, line), set()).add(cause)
    for path, line in sites.mentions:
        out.setdefault((path, line), set()).add("mention")
    return {k: "+".join(sorted(v)) for k, v in out.items()}


def _run(
    files: Mapping[str, str],
    ix: IndexFacts,
    *,
    owner: str = "",
    states: Mapping[str, str] | None = None,
) -> tuple[dict[tuple[str, int], str], Placement]:
    head = ix.target[0]
    names: tuple[str, ...] = (head.name, "Bar")
    if owner:  # and a member target's family classes, whose bases `bind` reads
        subclasses = ix.family.subclasses if ix.family else ()
        names += (owner, *(d.name for d in subclasses))
    facts = _parse(files, names)
    # every file read and every file an include names is indexed
    ix = replace(ix, indexed=ix.indexed.union(files, ix.includes, *ix.includes.values()))
    found = place(ix, facts)
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed)
    decls = found.owner_decls if owner else found.decls
    modules = module_set(owner or head.name, decls, facts, resolve)
    sites = bind(found, ix, facts, facts.keys(), states or {}, modules, resolve, "Bar")
    return _labels(sites), found


def _bind(
    ix: IndexFacts,
    facts: Mapping[str, FileFacts],
    followed: Set[str] = frozenset(),
    candidates: Set[str] | None = None,
) -> Sites:
    """`bind` over `facts`, with the module set of the target's name after `followed`."""
    found = place(ix, facts)
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed)
    modules = module_set(ix.target[0].name, found.decls, facts, resolve, followed)
    keys = facts.keys() if candidates is None else candidates
    return bind(found, ix, facts, keys, {}, modules, resolve, "Bar")


def _use(source: str) -> dict[int, str]:
    """A module target `Foo` in pkg/models.py, used by app/use.py: its lines' labels."""
    files = {"pkg/models.py": MODELS, "app/use.py": source}
    includes = {"app/use.py": frozenset({"pkg/models.py", "pkg/__init__.py"})}
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels.pop(("pkg/models.py", 1)) == "edit"
    return {line: label for (path, line), label in labels.items() if path == "app/use.py"}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from pkg.models import Foo\nFoo()\n", {1: "edit", 2: "edit"}),
        ("from pkg.models import Foo as F\nF()\n", {1: "edit"}),
        ("from other import Foo as F\nF()\n", {}),  # another module's Foo
        ("import pkg.models as pm\npm.Foo()\n", {2: "edit"}),
        ("import pkg.models\npkg.models.Foo\n", {2: "edit"}),
        ("from pkg import models\nmodels.Foo\n", {2: "edit"}),
        # a receiver bound other than by its import too may be any object
        ("from pkg import models\nmodels = load()\nmodels.Foo()\n", {3: "dynamic_dispatch"}),
        (
            "try:\n    from pkg import models\nexcept ImportError:\n    models = None\n"
            "models.Foo()\n",
            {5: "dynamic_dispatch"},
        ),
        ("from .gone import Foo\nFoo()\n", {1: "unbound_import", 2: "unbound_import"}),
        # a function-scope import binds a local, renamed with its reads
        ("def f():\n    from pkg.models import Foo\n    return Foo()\n", {2: "edit", 3: "edit"}),
        # a class-body import binds a class attribute, which `self.Foo` and `C.Foo` read
        (
            "class C:\n    from pkg.models import Foo\n    x = Foo()\n"
            "    def make(self):\n        return self.Foo()\n",
            {2: "unbound_import", 3: "unbound_import"},
        ),
        ("import importlib\nm = importlib.import_module(x)\nm.Foo\n", {3: "dynamic_dispatch"}),
        ("import importlib\nimportlib.import_module(x).Foo\n", {2: "dynamic_dispatch"}),
        ('__import__("pkg.models").models.Foo\n', {1: "dynamic_dispatch"}),
        ("x.Foo\nFoo = 1\nFoo\n", {}),  # another variable, and a member of another object
        ("from pkg.models import *\nfrom other import *\nFoo()\n", {3: "star_import"}),
        # a class body runs with its statement, before the module binds its own Foo, which
        # competes with the star import
        (
            "from pkg.models import *\nclass C:\n    kind = Foo\nFoo = 1\n",
            {3: "star_import", 4: "star_import"},
        ),
        # the star import supplies Foo when it runs, or when it runs last
        (
            "try:\n    from pkg.models import *\nexcept ImportError:\n    Foo = None\nFoo()\n",
            {4: "star_import", 5: "star_import"},
        ),
        (
            "from other import Foo\nfrom pkg.models import *\nFoo()\n",
            {1: "star_import", 3: "star_import"},
        ),
        # the star import may export another Foo, which it binds when it runs last
        (
            "from pkg.models import Foo\nfrom other import *\nFoo()\n",
            {1: "unbound_import", 3: "unbound_import"},
        ),
        ("Foo()\n", {}),  # free, with no star import to supply it
        ('patch("pkg.models.Foo")\npatch("pkg.other.Foo")\n', {1: "edit", 2: "mention"}),
        # a patch of the target's method names it through its module
        (
            'patch("pkg.models.Foo.save")\npatch("models.Foo.save")\n',
            {1: "edit", 2: "name_in_string"},
        ),
        (
            'from pkg.models import Foo\ndef f(x: "Foo", y: "list[Foo]"): pass\n',
            {1: "edit", 2: "annotation_string+edit"},
        ),
        ('def f(x: "Foo"): pass\nFoo = 1\n', {}),  # the module's own Foo is another
        # a type parameter, which the annotations of its def or class read
        ("from pkg.models import Foo\ndef f[Foo](x: Foo) -> Foo: ...\n", {1: "edit"}),
        ("from pkg.models import Foo\nclass C[Foo](list[Foo]): ...\n", {1: "edit"}),
        (
            'getattr(m, "Foo")\nglobals()["Foo"]\nprint("Foo")  # Foo\n',
            {1: "name_in_string", 2: "name_in_string", 3: "mention"},
        ),
        (
            'patch.object(m, "Foo")\nmock.patch.object(m, "Foo")\nvars(m)["Foo"]\n',
            {1: "name_in_string", 2: "name_in_string", 3: "name_in_string"},
        ),
        ("f(Foo=1)\n@pytest.mark.usefixtures('Foo')\ndef test(): pass\n", {2: "mention"}),
        # patch.multiple's keywords name the attributes it patches
        (
            "patch.multiple(models, Foo=DEFAULT)\nmocker.patch.multiple(m, Foo=1)\n",
            {1: "name_in_string", 2: "name_in_string"},
        ),
        # the first argument of a call that makes a type, assigned to another name or to
        # none, names it by a string
        (
            'Point = namedtuple("Foo", "x")\nclass C(NamedTuple("Foo", [])): pass\n',
            {1: "name_in_string", 2: "name_in_string"},
        ),
        ('Foo = namedtuple("Foo", "x")\n', {}),  # the module's own Foo
        # a class body reads the module's Foo in an annotation evaluated eagerly, and
        # when its own binding of Foo does not run
        (
            "from pkg.models import Foo\nclass C:\n    x: Foo\n    Foo = 1\n",
            {1: "file_not_edited", 3: "rebound_name"},
        ),
        (
            "from pkg.models import Foo\nclass C:\n    if flag:\n        Foo = 1\n    x = Foo()\n",
            {1: "file_not_edited", 5: "rebound_name"},
        ),
        (
            "import pkg.models as pm\nclass C:\n    try:\n        import compat as pm\n"
            "    except ImportError:\n        pass\n    x = pm.Foo()\n",
            {7: "rebound_name"},
        ),
    ],
)
def test_a_module_targets_occurrences(source: str, expected: dict[int, str]) -> None:
    assert _use(source) == expected


def test_a_module_receiver_past_the_root_cap_is_left_to_check() -> None:
    roots = "".join(f"r{i}.Foo\n" for i in range(MAX_RECEIVER_ROOTS))
    labels = _use(f"import pkg.models as pm\n{roots}pm.Foo()\n")
    assert labels == {MAX_RECEIVER_ROOTS + 2: "dynamic_dispatch"}


@pytest.mark.parametrize(
    "made", ['Foo = namedtuple("Foo", "x y")', 'Foo = typing.NewType("Foo", int)']
)
def test_a_type_made_by_a_call_is_renamed_in_the_call_too(made: str) -> None:
    target = replace(FOO, kind="variable", start_line=1)
    files = {
        "pkg/models.py": f"{made}\n",
        "app/use.py": 'from pkg.models import Foo\nBar2 = namedtuple("Foo", "x")\n',
    }
    ix = _ix(target, includes=USES_MODELS)
    facts = _parse(files, ("Foo", "Bar"))
    sites = _bind(replace(ix, indexed=frozenset(files)), facts)
    # the variable and the type's own name in the call
    name_col = made.index('"Foo"') + 1
    assert [(line, col) for line, col, *_ in sites.edits["pkg/models.py"]] == [
        (1, 0),
        (1, name_col),
    ]
    assert sites.edits["app/use.py"] == [(1, 23, 26, "Bar")]
    assert sites.unresolved == [("app/use.py", 2, "name_in_string")]


def test_a_class_attribute_made_by_a_call_is_renamed_in_the_call_too() -> None:
    field = Def("pkg.models::Owner::Point", "Point", "field", "pkg/models.py", 2, 2, ("t",))
    source = 'class Owner:\n    Point = namedtuple("Point", "x y")\n'
    labels, found = _run(
        {"pkg/models.py": source},
        _ix(field, family=Family(OWNER, (), (), (), (), (), True)),
        owner="Owner",
    )
    assert labels == {("pkg/models.py", 2): "edit"}
    assert len(found.decls) == 1


def test_a_type_parameter_declares_no_target() -> None:
    target = replace(FOO, kind="type", start_line=2)
    files = {"pkg/models.py": "def make[Foo](x: Foo) -> Foo: ...\ntype Foo = int\n"}
    labels, _ = _run(files, _ix(target))
    assert labels == {("pkg/models.py", 2): "edit"}


def test_an_annotation_above_the_definition_is_renamed() -> None:
    files = {"pkg/models.py": "def make() -> Foo: ...\nclass Foo: ...\n"}
    labels, _ = _run(files, _ix(replace(FOO, start_line=2)))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/models.py", 2): "edit"}


def test_an_import_of_a_submodule_named_like_the_target_binds_the_module() -> None:
    # the ingest's include edges hold the submodule `pkg.utils.slugify` of the import
    slugify = Def(
        "pkg.utils.slugify::slugify", "slugify", "function", "pkg/utils/slugify.py", 1, 1, ("t",)
    )
    files = {
        "pkg/utils/slugify.py": "def slugify(): pass\n",
        "app/use.py": "from pkg.utils import slugify\nslugify.slugify()\n",
    }
    includes = {"app/use.py": frozenset({"pkg/utils/slugify.py"})}
    labels, _ = _run(files, _ix(slugify, includes=includes))
    assert labels == {("pkg/utils/slugify.py", 1): "edit", ("app/use.py", 2): "edit"}


def test_a_module_that_only_ends_like_the_targets_is_not_renamed() -> None:
    # `json` is likely the standard library's, but `app.utils.json` ends with it: an
    # import from it and a receiver of it are left to check
    dumps = Def("app.utils.json::dumps", "dumps", "function", "app/utils/json.py", 1, 1, ("t",))
    files = {
        "app/utils/json.py": "def dumps(): pass\n",
        "app/api.py": (
            "import json\nfrom app.utils.json import pretty\njson.dumps(1)\n"
            "from json import dumps\ndumps()\n"
        ),
        "tests/test_api.py": 'patch("json.dumps")\npatch("app.utils.json.dumps")\n',
    }
    includes = {"app/api.py": frozenset({"app/utils/json.py"})}
    labels, _ = _run(files, _ix(dumps, includes=includes))
    assert labels == {
        ("app/utils/json.py", 1): "edit",
        ("app/api.py", 3): "unbound_import",
        ("app/api.py", 4): "unbound_import",
        ("app/api.py", 5): "unbound_import",
        ("tests/test_api.py", 1): "name_in_string",
        ("tests/test_api.py", 2): "edit",
    }


def test_an_absolute_import_inside_a_package_never_names_a_sibling() -> None:
    # `myapp/json.py` is an include for `from .json import ...`; `json` is the standard
    # library's, since the ladder reads no package the importer sits in as a root
    dumps = Def("myapp.json::dumps", "dumps", "function", "myapp/json.py", 1, 1, ("t",))
    files = {
        "myapp/__init__.py": "",
        "myapp/json.py": "def dumps(): pass\nclass CustomEncoder: pass\n",
        "myapp/api.py": (
            "import json\nfrom .json import CustomEncoder\njson.dumps(1)\n"
            "from json import dumps\ndumps()\n"
        ),
    }
    includes = {"myapp/api.py": frozenset({"myapp/json.py"})}
    labels, _ = _run(files, _ix(dumps, includes=includes))
    assert labels == {("myapp/json.py", 1): "edit"}


THROUGH_PACKAGE = "import pkg\npkg.models.Foo()\npkg.api.Foo()\n"


def test_a_module_read_through_a_package_is_its_submodule() -> None:
    # `import pkg` is the only include; `pkg.models` and `pkg.api` are files of the package
    files = {
        "pkg/models.py": MODELS,
        "pkg/api.py": "from .models import Foo\n",
        "app/use.py": THROUGH_PACKAGE,
    }
    includes = {"app/use.py": frozenset({"pkg/__init__.py"}), "pkg/api.py": frozenset({FOO.path})}
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("pkg/api.py", 1): "edit",
        ("app/use.py", 2): "edit",
        ("app/use.py", 3): "edit",
    }
    # `pkg/api.py` is never read: past the follow cap
    facts = _parse({"pkg/models.py": MODELS, "app/use.py": THROUGH_PACKAGE}, ("Foo", "Bar"))
    indexed = frozenset({"pkg/__init__.py", "pkg/api.py", *facts})
    ix = _ix(FOO, includes=includes, indexed=indexed)
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    assert _labels(_bind(ix, facts, full)) == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 2): "edit",
        ("app/use.py", 3): "unbound_import",
    }


@pytest.mark.parametrize("barrel", ["from .models import *\n", "from .models import Foo\n"])
def test_a_star_import_of_a_module_that_may_bind_another_foo_is_left_to_check(
    barrel: str,
) -> None:
    # `pkg2` exports its own Foo, which the later star import binds over the target
    other = Def("pkg2.models::Foo", "Foo", "class", "pkg2/models.py", 1, 1, ("o",))
    files = {
        "pkg/models.py": MODELS,
        "pkg2/models.py": "class Foo: pass\n",
        "pkg2/__init__.py": barrel,
        "app/use.py": "from pkg.models import *\nfrom pkg2 import *\nFoo()\n",
    }
    includes = {
        "app/use.py": frozenset({FOO.path, "pkg2/__init__.py"}),
        "pkg2/__init__.py": frozenset({"pkg2/models.py"}),
    }
    labels, _ = _run(files, _ix(FOO, same_name=(FOO, other), includes=includes))
    assert labels == {("pkg/models.py", 1): "edit", ("app/use.py", 3): "star_import"}


def test_a_dotted_string_names_a_module_under_a_src_root() -> None:
    target = replace(FOO, qualified_name="src.pkg.models::Foo", path="src/pkg/models.py")
    files = {
        "src/pkg/models.py": MODELS,
        "tests/t.py": 'patch("pkg.models.Foo")\npatch("src.pkg.models.Foo")\n',
    }
    labels, _ = _run(files, _ix(target))
    assert labels == {
        ("src/pkg/models.py", 1): "edit",
        ("tests/t.py", 1): "edit",
        ("tests/t.py", 2): "edit",
    }


APP = Def("myproj.app::app", "app", "variable", "myproj/app.py", 1, 1, ("t",))


def test_a_dotted_string_through_a_submodule_of_the_name_is_left_to_check() -> None:
    # `myproj.app` is the submodule before it is the package's attribute: an import,
    # `mock.patch` and `pkgutil.resolve_name` read it so, and `"myproj.app"` may be a
    # module path, as it is to `import_module`
    files = {
        "myproj/app.py": "app = Flask(__name__)\n",
        "myproj/__init__.py": "from .app import app\n",
        "tests/test_app.py": 'patch("myproj.app.db")\nimport_module("myproj.app")\n'
        'patch("myproj.app")\n',
    }
    labels, _ = _run(files, _ix(APP, includes={"myproj/__init__.py": frozenset({APP.path})}))
    assert labels == {
        (APP.path, 1): "edit",
        ("myproj/__init__.py", 1): "edit",
        **{("tests/test_app.py", n): "name_in_string" for n in (1, 2, 3)},
    }


def test_a_dotted_string_renames_a_class_after_its_modules_segment_only() -> None:
    target = Def("pkg.Foo::Foo", "Foo", "class", "pkg/Foo.py", 1, 1, ("t",))
    files = {
        "pkg/Foo.py": MODELS,
        "pkg/__init__.py": "from .Foo import Foo\n",
        "tests/t.py": 'patch("pkg.Foo.Foo")\n',
    }
    includes = {"pkg/__init__.py": frozenset({target.path})}
    ix = _ix(target, includes=includes, indexed=frozenset(files))
    sites = _bind(ix, _parse(files, ("Foo", "Bar")))
    assert sites.edits["tests/t.py"] == [(1, 15, 18, "Bar")]
    assert ("tests/t.py", 1, "name_in_string") in sites.unresolved


def test_a_module_under_a_manifest_root_is_named_by_imports_and_strings() -> None:
    target = replace(
        FOO, qualified_name="lib.python.pkg.models::Foo", path="lib/python/pkg/models.py"
    )
    files = {
        "lib/python/pkg/models.py": MODELS,
        "app/use.py": 'from pkg.models import Foo\npatch("pkg.models.Foo")\n',
    }
    ix = _ix(target, includes={"app/use.py": frozenset({target.path})})
    labels, _ = _run(files, replace(ix, roots={"app/use.py": ("lib/python",)}))
    assert labels == {
        (target.path, 1): "edit",
        ("app/use.py", 1): "edit",
        ("app/use.py", 2): "edit",
    }
    # with no root that explains the include, the import and the string are the agent's
    labels, _ = _run(files, ix)
    assert labels == {
        (target.path, 1): "edit",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "name_in_string",
    }


def test_a_string_in_a_literal_type_is_a_mention() -> None:
    files = {"pkg/models.py": 'class Foo:\n    pet_type: Literal["Foo"]\n'}
    labels, _ = _run(files, _ix(FOO))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/models.py", 2): "mention"}


DUMPS = Def("pkg.json::dumps", "dumps", "function", "pkg/json.py", 1, 1, ("t",))
FALLBACK = (
    "try:\n    from rapidjson import dumps\nexcept ImportError:\n    from pkg.json import dumps\n"
)


def test_a_fallback_import_from_another_module_is_left_to_check() -> None:
    # with the strings that name what it binds: an annotation and an `__all__` entry
    use = f'{FALLBACK}dumps()\ndef f(x: "dumps"): pass\n__all__ = ["dumps"]\n'
    files = {"pkg/json.py": "def dumps(): pass\n", "app/use.py": use}
    labels, _ = _run(files, _ix(DUMPS, includes={"app/use.py": frozenset({"pkg/json.py"})}))
    assert labels == {
        ("pkg/json.py", 1): "edit",
        **{("app/use.py", n): "unbound_import" for n in (2, 4, 5, 6, 7)},
    }


def test_an_import_of_a_files_fallback_import_is_left_to_check() -> None:
    files = {
        "pkg/json.py": "def dumps(): pass\n",
        "pkg/compat.py": FALLBACK,
        "app/use.py": "from pkg.compat import dumps\ndumps()\n",
    }
    includes = {
        "app/use.py": frozenset({"pkg/compat.py"}),
        "pkg/compat.py": frozenset({"pkg/json.py"}),
    }
    labels, _ = _run(files, _ix(DUMPS, includes=includes))
    assert labels == {
        ("pkg/json.py", 1): "edit",
        **{("pkg/compat.py", n): "unbound_import" for n in (2, 4)},
        **{("app/use.py", n): "unbound_import" for n in (1, 2)},
    }


def test_a_fallback_import_beside_the_definition_leaves_the_target_to_the_agent() -> None:
    # `pkg.json.dumps` may be `_speedups.dumps`: renaming the def alone would leave the
    # module binding the old name from the import, and its importers reading either
    files = {
        "pkg/json.py": "try:\n    from ._speedups import dumps\nexcept ImportError:\n"
        "    def dumps(obj): ...\ndumps(1)\n",
        "app/use.py": "from pkg.json import dumps\n",
    }
    ix = _ix(replace(DUMPS, start_line=4), includes={"app/use.py": frozenset({"pkg/json.py"})})
    labels, found = _run(files, ix)
    assert len(found.decls) == 1 and len(found.variables) == 1
    assert labels == {
        **{("pkg/json.py", n): "rebound_name" for n in (2, 4, 5)},
        ("app/use.py", 1): "unbound_import",
    }


BARREL = {
    "pkg/__init__.py": frozenset({"pkg/models.py"}),
    "app/use.py": frozenset({"pkg/__init__.py"}),
}
THROUGH_BARREL = "import pkg\npkg.Foo()\nfrom pkg import Foo as F\n"


def test_an_aliased_import_and_a_module_receiver_reach_the_target_through_a_barrel() -> None:
    files = {
        "pkg/models.py": MODELS,
        "pkg/__init__.py": "from .models import *\n",
        "app/use.py": THROUGH_BARREL,
    }
    labels, _ = _run(files, _ix(FOO, includes=BARREL))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 2): "edit",
        ("app/use.py", 3): "edit",
    }
    # the barrel is never read: past the follow cap
    facts = _parse({"pkg/models.py": MODELS, "app/use.py": THROUGH_BARREL}, ("Foo", "Bar"))
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    assert _labels(_bind(_ix(FOO, includes=BARREL), facts, full)) == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 2): "unbound_import",
        ("app/use.py", 3): "unbound_import",
    }


def test_an_import_of_a_barrel_whose_own_import_is_past_the_follow_cap_is_left_to_check() -> None:
    files = {
        "pkg/models.py": MODELS,
        "pkg/__init__.py": "from .sub import Foo\n",
        "app/use.py": "from pkg import Foo\nFoo()\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/sub/__init__.py"}),
        "app/use.py": frozenset({"pkg/__init__.py"}),
    }
    facts = _parse(files, ("Foo", "Bar"))
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    assert _labels(_bind(_ix(FOO, includes=includes), facts, full)) == {
        ("pkg/models.py", 1): "edit",
        ("pkg/__init__.py", 1): "unbound_import",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }


def test_a_module_that_star_imports_the_target_and_binds_the_name_is_left_to_check() -> None:
    files = {
        "pkg/models.py": MODELS,
        "pkg/compat.py": "from pkg.models import *\nclass Foo(Foo): pass\n",
        "app/use.py": "from pkg.compat import Foo\nFoo()\n",
    }
    includes = {
        "pkg/compat.py": frozenset({"pkg/models.py"}),
        "app/use.py": frozenset({"pkg/compat.py"}),
    }
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        # the base, which only the star import supplies, and the class it competes with
        ("pkg/compat.py", 2): "star_import",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }


@pytest.mark.parametrize("rebind", ["class Foo(Foo): pass\n", "Foo = wrap(Foo)\n"])
def test_an_import_of_the_target_its_file_binds_again_is_left_to_check(rebind: str) -> None:
    # app.forms.Foo is another object, which its importers read
    forms = Def("app.forms::Foo", "Foo", "class", "app/forms.py", 2, 2, ("f",))
    files = {
        "pkg/models.py": MODELS,
        "app/forms.py": f"from pkg.models import Foo\n{rebind}",
        "app/use.py": "from app.forms import Foo\nFoo()\n",
    }
    includes = {
        "app/forms.py": frozenset({"pkg/models.py"}),
        "app/use.py": frozenset({"app/forms.py"}),
    }
    labels, _ = _run(files, _ix(FOO, includes=includes, same_name=(FOO, forms)))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        **{(p, n): "unbound_import" for p in ("app/forms.py", "app/use.py") for n in (1, 2)},
    }


def test_an_all_entry_is_renamed_in_a_file_that_re_exports_the_target() -> None:
    files = {
        "pkg/models.py": MODELS,
        "pkg/__init__.py": 'from .models import *\n__all__ = ["Foo"]\n',
        "app/use.py": 'from other import Foo\n__all__ = ["Foo"]\n',
    }
    labels, _ = _run(files, _ix(FOO, includes={"pkg/__init__.py": frozenset({"pkg/models.py"})}))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/__init__.py", 2): "edit"}


LAZY_BARREL = (
    '__all__ = ["Foo"]\n'
    "def __getattr__(name):\n"
    '    return getattr(import_module(".models", __name__), name)\n'
)
LAZY_USE = "from pkg import Foo\nFoo()\nimport pkg\npkg.Foo()\nfrom pkg import Foo as F\n"


@pytest.mark.parametrize("submodule", [False, True])
def test_a_name_a_barrel_hands_out_from_its_getattr_is_left_to_check(submodule: bool) -> None:
    # `pkg` binds no Foo and has no star import: `from pkg import Foo` and `pkg.Foo` read
    # its module `__getattr__`, which returns the target, unless `pkg/Foo.py` is a
    # submodule, which they bind
    files = {"pkg/models.py": MODELS, "pkg/__init__.py": LAZY_BARREL, "app/use.py": LAZY_USE}
    includes = {"app/use.py": frozenset({"pkg/__init__.py"})}
    indexed = frozenset({"pkg/Foo.py"} if submodule else ())
    labels, _ = _run(files, _ix(FOO, includes=includes, indexed=indexed))
    reads = () if submodule else (1, 2, 4, 5)
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("pkg/__init__.py", 1): "name_in_string",
        **{("app/use.py", n): "unbound_import" for n in reads},
    }


@pytest.mark.parametrize(
    "entry",
    [
        '__all__ = ["Foo"] + more.__all__',
        '__all__ += ("Foo",)',
        '__all__.extend(["Foo"])',
        '__all__.append("Foo")',
        '__all__.insert(0, "Foo")',
    ],
)
def test_each_way_of_adding_to_all_is_renamed_in_a_file_that_re_exports_the_target(
    entry: str,
) -> None:
    files = {"pkg/models.py": MODELS, "pkg/__init__.py": f"from .models import *\n{entry}\n"}
    labels, _ = _run(files, _ix(FOO, includes={"pkg/__init__.py": frozenset({"pkg/models.py"})}))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/__init__.py", 2): "edit"}


# a barrel the module set loses: its second star import names a module with a star import
# of its own, which may bind another Foo
LOST_BARREL = {
    "pkg/models.py": MODELS,
    "pkg/__init__.py": "from .models import *\nfrom .extra import *\n",
    "pkg/extra.py": "from .more import *\n",
}
LOST_INCLUDES = {
    "pkg/__init__.py": frozenset({"pkg/models.py", "pkg/extra.py"}),
    "pkg/extra.py": frozenset({"pkg/more.py"}),
}


def test_an_all_entry_beside_a_star_import_the_set_cannot_trace_is_left_to_check() -> None:
    files = {
        **LOST_BARREL,
        "pkg/__init__.py": f'{LOST_BARREL["pkg/__init__.py"]}__all__ = ["Foo"]\n',
    }
    labels, _ = _run(files, _ix(FOO, includes=LOST_INCLUDES))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/__init__.py", 3): "star_import"}


@pytest.mark.parametrize("barrel", ["lost", "unread"])
def test_a_dotted_string_through_a_barrel_the_set_cannot_trace_is_left_to_check(
    barrel: str,
) -> None:
    # `pkg/__init__.py` may re-export Foo through a star import: the set lost it, or no
    # plan read it, since it does not name Foo
    use = {"app/use.py": 'patch("pkg.Foo")\npatch("pkg.other.Foo")\n'}
    if barrel == "lost":
        files, ix = {**LOST_BARREL, **use}, _ix(FOO, includes=LOST_INCLUDES)
    else:
        files, ix = (
            {"pkg/models.py": MODELS, **use},
            _ix(FOO, indexed=frozenset({"pkg/__init__.py"})),
        )
    labels, _ = _run(files, ix)
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 1): "name_in_string",
        ("app/use.py", 2): "mention",  # no module of the index
    }


def _edge(
    to: str, line: int, *, tier: str = "treesitter", conf: float = 1.0, kind: str = "calls"
) -> dict[tuple[str, int], tuple[EdgeHit, ...]]:
    return {("app/use.py", line): (EdgeHit(to, "f", kind, tier, conf),)}


def test_edges_cross_check_a_module_targets_bindings() -> None:
    files = {"pkg/models.py": MODELS, "app/use.py": "from pkg.models import Foo\nFoo()\nx.Foo()\n"}
    base = _ix(FOO, includes=USES_MODELS, same_name=(FOO, OTHER_FOO))
    # a strong edge only into another Foo makes the edit ambiguous, and the file atomic
    labels, _ = _run(files, replace(base, edges_at=_edge("o", 2)))
    assert labels[("app/use.py", 1)] == "file_not_edited"
    assert labels[("app/use.py", 2)] == "ambiguous_binding"
    # a weak one does not; a compiler edge into the target makes a call it missed ambiguous
    weak = _edge("o", 2, conf=0.5) | _edge("t", 3, tier="scip")
    labels, _ = _run(files, replace(base, edges_at=weak))
    assert [labels[("app/use.py", n)] for n in (1, 2, 3)] == ["edit", "edit", "ambiguous_binding"]
    stale = replace(base, edges_at=weak, scip_stale=frozenset({"app/use.py"}))
    assert ("app/use.py", 3) not in _run(files, stale)[0]


def test_a_declaration_is_not_cross_checked_against_what_its_line_calls() -> None:
    session = Def("app.db::session", "session", "variable", "app/db.py", 2, 2, ("t",))
    other = Def("lib.db::session", "session", "function", "lib/db.py", 1, 1, ("o",))
    files = {"app/db.py": "import db\nsession = db.session()\n"}
    edges = {("app/db.py", 2): (EdgeHit("o", "t", "calls", "treesitter", 1.0),)}
    labels, _ = _run(files, _ix(session, same_name=(session, other), edges_at=edges))
    assert labels == {("app/db.py", 2): "edit"}


@pytest.mark.parametrize(
    ("state", "cause"),
    [("changed", "changed_since_index"), ("index_stale", "index_stale_file")],
)
def test_a_changed_or_stale_file_keeps_no_edits(state: str, cause: str) -> None:
    files = {"pkg/models.py": MODELS, "app/use.py": "from pkg.models import Foo\nFoo()  # Foo\n"}
    labels, _ = _run(files, _ix(FOO, includes=USES_MODELS), states={"app/use.py": state})
    assert labels[("app/use.py", 1)] == cause
    assert labels[("app/use.py", 2)] == f"{cause}+mention"


def test_a_stale_files_code_occurrences_are_left_with_it() -> None:
    # its include edges predate the import, so the parse alone sees no use of the target
    files = {
        "pkg/models.py": MODELS,
        "app/use.py": "from pkg.models import Foo\nFoo()\nx.Foo  # Foo\n",
    }
    labels, _ = _run(files, _ix(FOO), states={"app/use.py": "index_stale"})
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 1): "index_stale_file",
        ("app/use.py", 2): "index_stale_file",
        ("app/use.py", 3): "index_stale_file+mention",
    }


def test_a_file_that_does_not_parse_cleanly_or_at_all_is_left_to_the_editor() -> None:
    files = {"pkg/models.py": MODELS, "app/use.py": "from pkg.models import Foo\nFoo(]\n"}
    labels, _ = _run(files, _ix(FOO, includes=USES_MODELS))
    assert set(labels.values()) - {"edit"} == {"parse_failed"}
    assert labels[("pkg/models.py", 1)] == "edit"
    facts = _parse({"pkg/models.py": MODELS}, ("Foo", "Bar"))
    facts["big.py"] = failed_facts("big.py", "b", "python", ("Foo", "Bar"), "too_large")
    assert _bind(_ix(FOO), facts).unresolved == [("big.py", 0, "file_too_large")]


@pytest.mark.parametrize(
    "source",
    [
        "from pkg.models import (Foo,\nFoo()\n",
        # the recovery swallows the import: its name and the use read a free Foo
        "if x\n    from pkg.models import Foo\nFoo()\n",
        "from pkg.models import Foo $\nFoo()\n",
    ],
)
def test_every_code_occurrence_in_a_file_with_a_syntax_error_is_left_to_check(
    source: str,
) -> None:
    labels = _use(source)
    lines = {n for n, text in enumerate(source.splitlines(), 1) if "Foo" in text}
    assert labels == dict.fromkeys(lines, "parse_failed")


def test_a_followed_file_that_did_not_parse_has_nothing_to_rename() -> None:
    # the barrel holds no `Foo`: it was followed, and only its importer is left to check
    facts = _parse(
        {"pkg/models.py": MODELS, "app/use.py": "from pkg import Foo\nFoo()\n"}, ("Foo", "Bar")
    )
    facts["pkg/__init__.py"] = failed_facts(
        "pkg/__init__.py", "b", "python", ("Foo", "Bar"), "parse_failed"
    )
    candidates = {"pkg/models.py", "app/use.py"}
    sites = _bind(_ix(FOO, includes=BARREL), facts, {"pkg/__init__.py"}, candidates)
    assert _labels(sites) == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }


def test_an_import_through_a_file_still_to_follow_is_left_to_check() -> None:
    # the caller's last round may leave the barrel unread
    facts = _parse(
        {"pkg/models.py": MODELS, "app/use.py": "from pkg import Foo\nFoo()\n"}, ("Foo", "Bar")
    )
    ix = _ix(FOO, includes=BARREL)
    resolve = resolver(ix.includes, ix.roots, ix.indexed)
    found = place(ix, facts)
    assert found is not None
    assert module_set("Foo", found.decls, facts, resolve).follow == ("pkg/__init__.py",)
    assert _labels(_bind(ix, facts)) == {
        ("pkg/models.py", 1): "edit",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }


DB_FOO = Def("pkg.db.models::Foo", "Foo", "class", "pkg/db/models.py", 1, 2, ("t",))


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # no pkg/models.py: `models` is what pkg's module binds, its `from .db import models`
        ("from pkg import models\nmodels.Foo()\n", {2: "unbound_import"}),
        ("from pkg import Order\nOrder.Foo\n", {}),  # no module of the set ends with Order
        ("from other import models\nmodels.Foo()\n", {}),  # no repository file
        ("import pkg\npkg.models.Foo()\n", {2: "unbound_import"}),  # through pkg's module
    ],
)
def test_a_module_receiver_a_repository_module_may_hold_is_left_to_check(
    source: str, expected: dict[int, str]
) -> None:
    files = {
        "pkg/db/models.py": MODELS,
        "pkg/__init__.py": "from .db import models\n",
        "app/use.py": source,
    }
    includes = {"app/use.py": frozenset({"pkg/__init__.py"})}
    labels, _ = _run(files, _ix(DB_FOO, includes=includes))
    assert labels.pop(("pkg/db/models.py", 1)) == "edit"
    assert {line: label for (_, line), label in labels.items()} == expected


FIXTURE = Def("tests.conftest::db", "db", "fixture", "tests/conftest.py", 2, 3, ("fx",))
CONFTEST = "@pytest.fixture\ndef db():\n    return 1\n"
FX_EDGE = EdgeHit("fx", "t", "fixture_use", "treesitter", 1.0)


def _lines(labels: Mapping[tuple[str, int], str], path: str) -> dict[int, str]:
    return {line: label for (p, line), label in labels.items() if p == path}


@pytest.mark.parametrize(
    ("confidence", "expected"),
    [
        (1.0, "edit"),
        (0.8, "edit"),
        (0.6, "weak_binding"),  # a fixture of the name found only repo-wide
        (None, "weak_binding"),  # a test's request, no edge
    ],
)
def test_a_request_of_the_only_fixture_of_its_name_follows_its_edges(
    confidence: float | None, expected: str
) -> None:
    files = {
        "tests/conftest.py": CONFTEST,
        "tests/test_a.py": "@pytest.mark.usefixtures('db')\ndef test_a(db):\n    assert db\n",
    }
    hit = EdgeHit("fx", "t", "fixture_use", "treesitter", confidence or 0.0)
    edges = {("tests/test_a.py", 2): (hit,)} if confidence is not None else {}
    labels, _ = _run(files, _ix(FIXTURE, edges_at=edges))
    assert _lines(labels, "tests/test_a.py") == dict.fromkeys((1, 2, 3), expected)


SUB_DB = Def("tests.sub.conftest::db", "db", "fixture", "tests/sub/conftest.py", 2, 3, ("sdb",))
# every definition of `db` the census holds, the target's included, and none a fixture
CAPPED = tuple(
    Def(f"m{n}::db", "db", "function", f"m{n}.py", 1, 1, (f"f{n}",))
    for n in range(MAX_SAME_NAME_DEFS - 1)
)


@pytest.mark.parametrize(
    ("target", "same_name", "own"),
    [
        (FIXTURE, (FIXTURE, SUB_DB), "tests/conftest.py"),
        # the sub `db` overrides the root one for the tests below it, which `user` serves
        (SUB_DB, (FIXTURE, SUB_DB), "tests/sub/conftest.py"),
        (FIXTURE, (FIXTURE, *CAPPED), "tests/conftest.py"),  # a fixture past the cap
    ],
)
def test_a_request_is_left_to_check_beside_another_fixture_of_its_name(
    target: Def, same_name: tuple[Def, ...], own: str
) -> None:
    # pytest gives `user` its `db` from where the test that requests `user` stands:
    # tests/sub/test_x.py gets the sub `db`, while the index's edge names the root one
    files = {
        "tests/conftest.py": f"{CONFTEST}@pytest.fixture\ndef user(db):\n    return db.user()\n",
        "tests/sub/conftest.py": "@pytest.fixture\ndef db():\n    return 2\n",
        "tests/sub/test_x.py": "def test_x(user):\n    assert user\n",
    }
    edges = {("tests/conftest.py", 5): (FX_EDGE,)}
    labels, _ = _run(files, _ix(target, edges_at=edges, same_name=same_name))
    assert labels.pop((own, 2)) == "edit"
    assert labels == {("tests/conftest.py", n): "weak_binding" for n in (5, 6)}


@pytest.mark.parametrize(
    ("sub", "same_name"),
    [
        # the index names it `sub_db`, while pytest serves it as `db`
        ('@pytest.fixture(name="db")\ndef sub_db():\n    return 2\n', (FIXTURE,)),
        # the index reads `pytest.fixture` alone, and records this one as a function
        (
            "@pytest_asyncio.fixture\nasync def db():\n    return 2\n",
            (FIXTURE, replace(SUB_DB, kind="function")),
        ),
    ],
)
def test_a_request_is_left_to_check_beside_a_fixture_the_index_names_otherwise(
    sub: str, same_name: tuple[Def, ...]
) -> None:
    # pytest gives test_x the sub conftest's fixture, while the index's edge names the root
    files = {
        "tests/conftest.py": CONFTEST,
        "tests/sub/conftest.py": sub,
        "tests/sub/test_x.py": "def test_x(db):\n    assert db == 2\n",
    }
    edges = {("tests/sub/test_x.py", 1): (replace(FX_EDGE, confidence=0.8),)}
    labels, _ = _run(files, _ix(FIXTURE, edges_at=edges, same_name=same_name))
    assert labels.pop(("tests/conftest.py", 2)) == "edit"
    assert _lines(labels, "tests/sub/test_x.py") == {1: "weak_binding", 2: "weak_binding"}


def test_a_fixture_methods_requests_are_left_to_check() -> None:
    # pytest gives a fixture method to the tests of its class alone: `test_y` gets the
    # conftest's `db`, while the index's edge from it names the method in its own module
    method = Def("tests.test_a::TestA::db", "db", "fixture", "tests/test_a.py", 3, 4, ("fx",))
    source = (
        "class TestA:\n"
        "    @pytest.fixture\n"
        "    def db(self):\n"
        "        return 1\n"
        "    @pytest.mark.usefixtures('db')\n"
        "    def test_a(self): pass\n"
        "    def test_b(self, db):\n"
        "        assert db\n"
        "    def test_c(self, request):\n"
        "        assert request.getfixturevalue('db')\n"
        "def test_y(db):\n"
        "    assert db\n"
    )
    files = {"tests/conftest.py": CONFTEST, "tests/test_a.py": source}
    edges = {("tests/test_a.py", n): (FX_EDGE,) for n in (6, 7, 11)}
    ix = _ix(method, edges_at=edges, same_name=(method, FIXTURE))
    labels, found = _run(files, ix, owner="TestA")
    assert found.scope == "member"
    assert _lines(labels, "tests/test_a.py") == {
        3: "edit",
        **dict.fromkeys((5, 7, 8, 11, 12), "weak_binding"),
        10: "name_in_string",  # a request by name
    }


@pytest.mark.parametrize(
    ("override", "target", "files"),
    [
        # the `db` it overrides is a plugin's, outside the index
        ("@pytest.fixture\ndef db(db):\n    return wrap(db)\n", SUB_DB, {}),
        (
            '@pytest.fixture(name="db")\ndef wrapped(db):\n    return wrap(db)\n',
            FIXTURE,
            {"tests/conftest.py": CONFTEST},
        ),
    ],
)
def test_a_fixture_that_requests_the_fixture_it_overrides_is_left_to_check(
    override: str, target: Def, files: dict[str, str]
) -> None:
    # pytest gives the parameter the `db` above the override, never the override itself,
    # which the index's nearest-first edge names
    files = {**files, "tests/sub/conftest.py": override}
    edge = replace(FX_EDGE, to_id=target.ids[0])
    labels, _ = _run(
        files, _ix(target, edges_at={("tests/sub/conftest.py", 2): (edge,)}, same_name=(target,))
    )
    # the override's own name is renamed when it is the target, never its parameter
    own = "edit+" if target is SUB_DB else ""
    sub = _lines(labels, "tests/sub/conftest.py")
    assert sub.pop(1, "mention") == "mention"  # the decorator's `name="db"`
    assert sub == {2: f"{own}weak_binding", 3: "weak_binding"}


@pytest.mark.parametrize(
    ("marks", "expected"),
    [
        ('@pytest.mark.parametrize(("value", "db"), [(1, None)])\n', "weak_binding"),
        ('@pytest.mark.parametrize(["value", "db"], [(1, None)])\n', "weak_binding"),
        ('@pytest.mark.parametrize("value, db", [(1, None)])\n', "weak_binding"),
        ('@pytest.mark.parametrize(argnames="db", argvalues=[None])\n', "weak_binding"),
        # `indirect=` hands the values to the fixture of the name, which may be any
        ('@pytest.mark.parametrize("value", [1], indirect=True)\n', "weak_binding"),
        ("@pytest.mark.parametrize(NAMES, VALUES)\n", "weak_binding"),
        ('@pytest.mark.parametrize("db", [None])\nclass TestA:\n', "weak_binding"),
        ('pytestmark = [pytest.mark.parametrize("db", [None])]\n', "weak_binding"),
        (
            'pytestmark = []\npytestmark += [pytest.mark.parametrize("db", [None])]\n',
            "weak_binding",
        ),
        ('if X:\n    pytestmark = pytest.mark.parametrize("db", [None])\n', "weak_binding"),
        ('NAME = "db"\n@pytest.mark.parametrize(f"{NAME}", [None])\n', "weak_binding"),
        # a mark the parse cannot see through may be a parametrize mark
        ('sqlite_only = pytest.mark.parametrize("db", [None])\n@sqlite_only\n', "weak_binding"),
        ("pytestmark = SHARED\n", "weak_binding"),
        ("pytestmark = [pytest.mark.slow, *SHARED]\n", "weak_binding"),
        ("pytestmark.append(SHARED)\n", "weak_binding"),
        ('@pytest.mark.parametrize("value", [1])\n', "edit"),
        ('pytestmark = pytest.mark.parametrize("value", [1])\n', "edit"),
        ("pytestmark = pytest.mark.asyncio\n@pytest.mark.slow\n", "edit"),
        ('pytestmark = []\npytestmark += [pytest.mark.parametrize("value", [1])]\n', "edit"),
    ],
)
def test_a_parameter_a_parametrize_mark_may_name_is_left_to_check(
    marks: str, expected: str
) -> None:
    # parametrize gives `db` its values in place of the fixture: renaming the parameter
    # alone fails at collection
    body = "    " if "class" in marks else ""
    test = f"{marks}{body}def test_a(value, db):\n{body}    assert db is None\n"
    line = test.count("\n", 0, test.index("def test_a")) + 1
    files = {"tests/conftest.py": CONFTEST, "tests/test_a.py": test}
    labels, _ = _run(files, _ix(FIXTURE, edges_at={("tests/test_a.py", line): (FX_EDGE,)}))
    found = _lines(labels, "tests/test_a.py")
    assert {n: found.pop(n) for n in (line, line + 1)} == dict.fromkeys((line, line + 1), expected)
    assert set(found.values()) <= {"mention"}  # the mark's own string


def test_a_parameter_with_no_edge_is_left_to_check_in_a_test_or_a_fixture() -> None:
    files = {
        "tests/conftest.py": f"{CONFTEST}@pytest.fixture\ndef user(db):\n    return db\n",
        "tests/helpers.py": "def helper(db):\n    return db\nf = lambda db: db\n",
        "app/fixtures.py": "@pytest.fixture\ndef user(db):\n    return db\n",
    }
    labels, _ = _run(files, _ix(FIXTURE))
    assert labels == {
        ("tests/conftest.py", 2): "edit",
        **{("tests/conftest.py", n): "weak_binding" for n in (5, 6)},
        **{("app/fixtures.py", n): "weak_binding" for n in (2, 3)},
    }


def test_a_usefixtures_mark_on_a_class_or_a_module_is_left_to_check() -> None:
    files = {
        "tests/conftest.py": CONFTEST,
        "tests/test_a.py": "pytestmark = pytest.mark.usefixtures('db')\n"
        "@pytest.mark.usefixtures('db')\nclass TestA:\n    def test_a(self): pass\n",
    }
    labels, _ = _run(files, _ix(FIXTURE, edges_at={("tests/test_a.py", 4): (FX_EDGE,)}))
    assert _lines(labels, "tests/test_a.py") == {1: "weak_binding", 2: "weak_binding"}


def test_a_fixture_named_by_its_decorator_renames_only_its_function() -> None:
    files = {
        "tests/conftest.py": '@pytest.fixture(name="db")\ndef db():\n    return 1\n',
        "tests/test_a.py": "@pytest.mark.usefixtures('db')\ndef test_a(db):\n    assert db\n",
    }
    labels, found = _run(files, _ix(FIXTURE, edges_at={("tests/test_a.py", 2): (FX_EDGE,)}))
    assert found.fixture_name == "db"
    assert labels == {
        ("tests/conftest.py", 1): "mention",
        ("tests/conftest.py", 2): "edit",
        ("tests/test_a.py", 1): "mention",
    }


OWNER = Def("pkg.models::Owner", "Owner", "class", "pkg/models.py", 1, 9, ("own",))
SAVE = Def("pkg.models::Owner::save", "save", "function", "pkg/models.py", 2, 3, ("t",))
CALL = EdgeHit("t", "u", "calls", "treesitter", 1.0)  # a call the index binds to SAVE
MEMBER_MODELS = (
    "class Owner:\n"
    "    def save(self):\n"
    "        return self.save()\n"
    "    @property\n"
    "    def size(self): return 1\n"
    "    alias = property(save)\n"
    "class Sub(Owner):\n"
    "    def go(self):\n"
    "        return super().save(), self.save\n"
    "    def legacy(self):\n"
    "        return super(Sub, self).save()\n"
    "    def past(self):\n"
    "        return super(Owner, self).save()\n"  # the class after Owner in self's order
)


def _member(
    use: str,
    *,
    family: Family | None = None,
    files: Mapping[str, str] | None = None,
    **kw: object,
) -> dict[tuple[str, int], str]:
    """A member target `Owner.save` used by app/use.py, beside `files`: every label."""
    family = family or Family(
        OWNER,
        (replace(OWNER, qualified_name="pkg.models::Sub", name="Sub", start_line=7),),
        (),
        (),
        (),
        (),
        True,
    )
    ix = _ix(SAVE, **{"family": family, "includes": USES_MODELS, **kw})
    sources = {"pkg/models.py": MEMBER_MODELS, "app/use.py": use, **(files or {})}
    labels, found = _run(sources, ix, owner="Owner")
    assert found.scope == "member" and found.owner == "Owner"
    return labels


@pytest.mark.parametrize("generic", ["", "[T]"])  # a method's type parameters lie between
def test_a_member_targets_definition_file(generic: str) -> None:
    models = MEMBER_MODELS.replace("(self)", f"{generic}(self)")
    labels = _member("", files={"pkg/models.py": models})
    assert labels == {
        **{("pkg/models.py", n): "edit" for n in (2, 3, 6, 9, 11)},
        ("pkg/models.py", 13): "dynamic_dispatch",
    }


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("from pkg.models import Owner\nOwner.save(x)\n", {2: "edit"}),
        ("from pkg.models import Owner as O\nO.save(x)\n", {2: "edit"}),
        ("import pkg.models\npkg.models.Owner.save(x)\n", {2: "edit"}),
        ("from pkg.models import Owner\nx = Owner()\nx.save()\n", {3: "edit"}),
        ("from pkg.models import Owner\nOwner().save()\n", {2: "edit"}),
        (
            "import pkg.models as m\nm.Owner(1).save()\nm.Owner.make().save()\n",
            {2: "edit", 3: "dynamic_dispatch"},
        ),
        ("from pkg.models import Owner\ndef f(x: Owner):\n    x.save()\n", {3: "edit"}),
        # the owner or its module rebound beside its import may be another object
        (
            "from pkg.models import Owner\nOwner = wrap(Owner)\nOwner.save(x)\nOwner().save()\n",
            {3: "dynamic_dispatch", 4: "dynamic_dispatch"},
        ),
        ("import pkg.models as m\nm = load()\nm.Owner.save(x)\n", {3: "dynamic_dispatch"}),
        ("x = []\nx.save()\nclass Other: pass\n", {}),  # a builtin's member
        # a receiver rebound to another type, or from a builtin to the owner, is untyped
        (
            "from pkg.models import Owner\nx = Owner()\nx = Other()\nx.save()\n",
            {4: "dynamic_dispatch"},
        ),
        ("from pkg.models import Owner\nx = []\nx = Owner()\nx.save()\n", {4: "dynamic_dispatch"}),
        # a class outside the family that does not define `save` may reach the owner's
        # through a subclass deeper than the family reads
        ("class Other: pass\nx = Other()\nx.save()\n", {3: "dynamic_dispatch"}),
        # a mixin's `self.save()` may reach the owner's; a class with its own `save` does not
        (
            "class SaveMixin:\n    def persist(self):\n        return self.save()\n",
            {3: "dynamic_dispatch"},
        ),
        (
            "class Apart:\n    def save(self): pass\n    def go(self):\n        return self.save()\n",
            {},
        ),
        ("def run(x):\n    x.save()\n", {2: "dynamic_dispatch"}),
        (
            'getattr(x, "save")\npatch("pkg.models.Owner.save")\n"save"\n',
            {1: "name_in_string", 2: "edit", 3: "mention"},
        ),
        (
            'patch.object(Owner, "save")\nmocker.patch.object(x, "save")\n'
            'sorted(xs, key=attrgetter("save"))\nmethodcaller("save")\n',
            {1: "name_in_string", 2: "name_in_string", 3: "name_in_string", 4: "name_in_string"},
        ),
        # a patch through a family subclass, which inherits the method
        (
            'patch("pkg.models.Sub.save")\npatch("pkg.models.Apart.save")\n',
            {1: "name_in_string", 2: "mention"},
        ),
        ("f(save=1)\n", {}),  # a method target: keyword arguments are another function's
        ("patch.multiple(Owner, save=DEFAULT)\n", {1: "name_in_string"}),
    ],
)
def test_a_member_targets_uses(use: str, expected: dict[int, str]) -> None:
    labels = _member(use)
    assert {k[1]: v for k, v in labels.items() if k[0] == "app/use.py"} == expected


def test_a_receiver_a_nested_scope_or_the_method_rebinds_is_not_the_methods() -> None:
    # a nested def's or lambda's parameter, a comprehension's target and a rebinding in
    # the method may be any object, and a closure reads the method's `self` late
    run = (
        "    def run(self, items):\n"
        "        def cb(self):\n"
        "            return self.save()\n"
        "        map(lambda self: self.save(), items)\n"
        "        [self.save() for self in items]\n"
        "        return lambda: self.save()\n"
        "    def swap(self, other):\n"
        "        self = other\n"
        "        return self.save()\n"
    )
    labels = _member("", files={"pkg/models.py": MEMBER_MODELS + run})
    assert {line: labels[("pkg/models.py", line)] for line in (16, 17, 18, 19, 22)} == (
        dict.fromkeys((16, 17, 18, 19, 22), "dynamic_dispatch")
    )


def test_a_member_on_another_class_that_defines_the_name_is_not_the_target() -> None:
    other = Def("app.use::Other::save", "save", "function", "app/use.py", 2, 2, ("o",))
    use = "class Other:\n    def save(self): pass\nx = Other()\nx.save()\n"
    assert _member(use, same_name=(SAVE, other)) == _member("")
    # a module-level function of the name makes its module no class that defines it
    function = Def("util::save", "save", "function", "util.py", 1, 1, ("u",))
    use = "class util:\n    pass\nx = util()\nx.save()\n"
    assert _member(use, same_name=(SAVE, function))[("app/use.py", 4)] == "dynamic_dispatch"


BASE_SAVE = Def("lib.base::Base::save", "save", "function", "lib/base.py", 2, 2, ("b",))
NESTED_SAVE = Def("lib.base::outer::save", "save", "function", "lib/base.py", 2, 2, ("n",))


@pytest.mark.parametrize(
    ("other", "source", "use", "expected"),
    [
        # this file's `Base` defines no `save`, though lib/base.py's `Base` does
        (
            BASE_SAVE,
            "class Base:\n    def save(self): pass\n",
            "class Base:\n    def persist(self):\n        return self.save()\n"
            "x = Base()\nx.save()\n",
            {3: "dynamic_dispatch", 5: "dynamic_dispatch"},
        ),
        # an imported `Base` is matched by the file its import resolves to
        (
            BASE_SAVE,
            "class Base:\n    def save(self): pass\n",
            "from lib.base import Base\nx = Base()\nx.save()\n",
            {},
        ),
        (
            BASE_SAVE,
            "class Base:\n    def save(self): pass\n",
            "import lib.base as lb\nx = lb.Base()\nx.save()\n",
            {},
        ),
        # ... and is no match when it resolves to no file
        (
            BASE_SAVE,
            "class Base:\n    def save(self): pass\n",
            "from lib.gone import Base\nx = Base()\nx.save()\n",
            {3: "dynamic_dispatch"},
        ),
        # a nested def's enclosing function is no class
        (
            NESTED_SAVE,
            "def outer():\n    def save(): pass\n",
            "from lib.base import outer\nx = outer()\nx.save()\n",
            {3: "dynamic_dispatch"},
        ),
    ],
)
def test_a_class_that_defines_the_name_elsewhere_is_matched_by_its_file(
    other: Def, source: str, use: str, expected: dict[int, str]
) -> None:
    includes = {"app/use.py": frozenset({"pkg/models.py", "lib/base.py"})}
    labels = _member(use, files={"lib/base.py": source}, same_name=(SAVE, other), includes=includes)
    assert {k[1]: v for k, v in labels.items() if k[0] == "app/use.py"} == expected


def test_a_family_subclass_named_like_another_class_that_defines_the_name_is_not_dropped() -> None:
    # pkg/sub.py's `Sub` inherits the owner's `save`; other/x.py's `Sub` defines its own
    sub = replace(OWNER, qualified_name="pkg.sub::Sub", name="Sub", path="pkg/sub.py", start_line=2)
    other = Def("other.x::Sub::save", "save", "function", "other/x.py", 2, 2, ("o",))
    files = {
        "pkg/sub.py": "from pkg.models import Owner\nclass Sub(Owner):\n    pass\n",
        "other/x.py": "class Sub:\n    def save(self): pass\n",
    }
    includes = {
        "app/use.py": frozenset({"pkg/sub.py"}),
        "pkg/sub.py": frozenset({"pkg/models.py"}),
    }
    labels = _member(
        "from pkg.sub import Sub\nx = Sub()\nx.save()\n",
        family=Family(OWNER, (sub,), (), (), (), (), True),
        files=files,
        same_name=(SAVE, other),
        includes=includes,
    )
    assert labels[("app/use.py", 3)] == "dynamic_dispatch"


@pytest.mark.parametrize(
    ("hits", "expected"),
    [
        ((EdgeHit("t", "f", "calls", "scip", 1.0),), "edit"),
        (
            (EdgeHit("t", "f", "calls", "scip", 1.0), EdgeHit("o", "f", "calls", "scip", 1.0)),
            "ambiguous_binding",
        ),
        ((EdgeHit("o", "f", "calls", "treesitter", 0.95),), None),
        ((EdgeHit("t", "f", "calls", "treesitter", 0.5),), "weak_binding"),
        ((EdgeHit("t", "f", "uses_type", "scip", 1.0),), "dynamic_dispatch"),
    ],
)
def test_edges_decide_a_member_whose_receiver_the_parse_cannot_type(
    hits: tuple[EdgeHit, ...], expected: str | None
) -> None:
    other = Def("x::Other::save", "save", "function", "x.py", 1, 1, ("o",))
    labels = _member(
        "def run(x):\n    x.save()\n", same_name=(SAVE, other), edges_at={("app/use.py", 2): hits}
    )
    assert labels.get(("app/use.py", 2)) == expected


def test_an_edge_into_another_definition_binds_no_member_beside_another_on_its_line() -> None:
    other = Def("x::Other::save", "save", "function", "x.py", 1, 1, ("o",))
    hits = (EdgeHit("o", "f", "calls", "scip", 1.0),)
    labels = _member(
        "def run(a, b):\n    a.save(); b.save()\n",
        same_name=(SAVE, other),
        edges_at={("app/use.py", 2): hits},
    )
    assert labels[("app/use.py", 2)] == "dynamic_dispatch"


def test_an_override_family_and_an_external_base_are_reported() -> None:
    elsewhere = Def("lib::Base::save", "save", "function", "lib.py", 4, 4, ("b",))
    family = Family(OWNER, (), (), ("Remote", "object"), (), (elsewhere,), True)
    labels = _member("", family=family)
    assert labels[("pkg/models.py", 3)] == "override_family"  # self.save in the owner
    assert labels[("lib.py", 4)] == "override_family"
    assert labels[("pkg/models.py", 2)] == "edit+external_base"
    allowed = _member("", family=Family(OWNER, (), (), ("object", "abc.ABC"), (), (), True))
    assert "external_base" not in allowed.values()


@pytest.mark.parametrize(
    "bases",
    ["Mixin, Owner", "Owner, Mixin", "*mixins, Owner", "pkg.Mixin, Owner[int]"],
)
@pytest.mark.parametrize("calls", [True, False])
def test_a_subclass_with_another_base_leaves_the_familys_receivers_to_check(
    bases: str, calls: bool
) -> None:
    # the mixin's `save` may come first in Sub's method order: then Sub's `self.save()`
    # and `super().save()` call it, and so does Owner's `self.save()` on a Sub
    body = "    def go(self):\n        return self.save(), super().save()\n"
    models = (
        "class Owner:\n"
        "    def save(self): pass\n"
        "    def run(self):\n"
        "        return self.save()\n"
        "class Mixin:\n"
        "    def save(self): pass\n"
        f"class Sub({bases}):\n"
        f"{body if calls else '    pass\n'}"
    )
    sub = replace(OWNER, qualified_name="pkg.models::Sub", name="Sub", start_line=7)
    family = Family(OWNER, (sub,), (), (), (), (), True)
    labels = _member("", family=family, files={"pkg/models.py": models})
    expected = {
        ("pkg/models.py", 2): "edit",
        ("pkg/models.py", 4): "dynamic_dispatch",
        ("pkg/models.py", 7): "override_family",
    }
    if calls:
        expected["pkg/models.py", 9] = "dynamic_dispatch"
    assert labels == expected


MIXED_MODELS = (
    "class Owner:\n"
    "    def save(self): pass\n"
    "    def run(self):\n"
    "        return self.save()\n"
    "class Mid(Owner):\n"
    "    pass\n"
    "class Mixin:\n"
    "    def save(self): pass\n"
    "class Leaf(Mixin, Mid):\n"
    "    pass\n"
)
MID = replace(OWNER, qualified_name="pkg.models::Mid", name="Mid", start_line=5)
LEAF = replace(OWNER, qualified_name="pkg.models::Leaf", name="Leaf", start_line=9)
# `class SqlRepo(AuditMixin, Owner): pass` in a file without `save`, which no plan parses
SQL_REPO = replace(OWNER, qualified_name="pkg.sql::SqlRepo", name="SqlRepo", path="pkg/sql.py")


@pytest.mark.parametrize(
    ("subclasses", "site"),
    [((MID, LEAF), ("pkg/models.py", 9)), ((SQL_REPO,), ("pkg/sql.py", 1))],
)
def test_a_subclass_with_another_base_beyond_the_parse_leaves_the_familys_receivers_to_check(
    subclasses: tuple[Def, ...], site: tuple[str, int]
) -> None:
    # Leaf's base `Mid` names no searched name, and SqlRepo's file is not parsed: the
    # mixin's `save` comes first in their method order, and Owner's `self.save()` on
    # one of them calls it
    family = Family(OWNER, subclasses, (), (), (), (), True)
    labels = _member("", family=family, files={"pkg/models.py": MIXED_MODELS})
    assert labels == {
        ("pkg/models.py", 2): "edit",
        ("pkg/models.py", 4): "dynamic_dispatch",
        site: "override_family",
    }


def test_the_bases_of_a_subclass_the_facts_do_not_read_may_be_any_class() -> None:
    ix = _ix(SAVE, family=Family(OWNER, (MID, LEAF, SQL_REPO), (), (), (), (), True))
    resolve = resolver({}, {}, frozenset())
    searched = _parse({"pkg/models.py": MIXED_MODELS}, ("save", "Bar", "Owner", "Mid", "Leaf"))
    assert foreign_bases(ix, searched, resolve) == {
        ("pkg/models.py", 9): ("Mixin",),
        ("pkg/sql.py", 1): ("",),  # not parsed
    }
    # Leaf's file not searched for its name, or holding a syntax error
    unsearched = _parse({"pkg/models.py": MIXED_MODELS}, ("save", "Bar", "Owner"))
    broken = _parse({"pkg/models.py": f"{MIXED_MODELS}def (:\n"}, searched["pkg/models.py"].names)
    for facts in (unsearched, broken):
        assert foreign_bases(ix, facts, resolve)[("pkg/models.py", 9)] == ("",)
    # a base the parse cannot name
    source = "class Owner:\n    pass\nclass Sub(Owner, make_base()):\n    pass\n"
    facts = _parse({"pkg/models.py": source}, ("Owner", "Sub"))
    sub = replace(OWNER, qualified_name="pkg.models::Sub", name="Sub", start_line=3)
    family = Family(OWNER, (sub,), (), (), (), (), True)
    assert foreign_bases(_ix(SAVE, family=family), facts, resolve) == {("pkg/models.py", 3): ("",)}


@pytest.mark.parametrize(
    ("imports", "base", "rebind", "foreign"),
    [
        ("from pkg.models import Owner\n", "Owner", "", ()),
        ("import pkg.models as pm\n", "pm.Owner", "", ()),
        ("import pkg.models\n", "pkg.models.Owner", "", ()),
        # another module's class of the name, a free name, and one a star import may bind
        ("from ext.orm import models\n", "models.Owner", "", ("Owner",)),
        ("", "Owner", "", ("Owner",)),
        ("from pkg.models import *\n", "Owner", "", ("Owner",)),
        ("from pkg.models import Owner\nfrom pkg.helpers import *\n", "Owner", "", ("Owner",)),
        # an import bound again, here or in the owner's file
        ("from pkg.models import Owner\nOwner = wrap(Owner)\n", "Owner", "", ("Owner",)),
        ("from pkg.models import Owner\n", "Owner", "Owner = wrap(Owner)\n", ("Owner",)),
    ],
)
def test_a_base_is_a_family_class_only_through_a_binding_of_it(
    imports: str, base: str, rebind: str, foreign: tuple[str, ...]
) -> None:
    source = f"{imports}class User({base}):\n    pass\n"
    line = source.count("\n") - 1
    user = replace(OWNER, qualified_name="pkg.user::User", name="User", path="pkg/user.py")
    family = Family(OWNER, (replace(user, start_line=line),), (), (), (), (), True)
    files = {"pkg/models.py": f"class Owner:\n    pass\n{rebind}", "pkg/user.py": source}
    facts = _parse(files, ("save", "Bar", "Owner", "User"))
    resolve = resolver({"pkg/user.py": frozenset({"pkg/models.py"})}, {}, frozenset(files))
    expected = {("pkg/user.py", line): foreign} if foreign else {}
    assert foreign_bases(_ix(SAVE, family=family), facts, resolve) == expected


def test_a_base_named_like_a_family_class_in_another_module_is_another_base() -> None:
    # User's method order is User, models.Model, ..., Owner: both calls reach ext.orm's
    # `Model.save` before the rename, and Owner's renamed method after it
    models = (
        "class Owner:\n"
        "    def save(self): pass\n"
        "    def run(self):\n"
        "        return self.save()\n"
        "class Model(Owner):\n"
        "    pass\n"
    )
    user = (
        "from ext.orm import models\n"
        "from pkg.models import Owner\n"
        "class User(models.Model, Owner):\n"
        "    def go(self):\n"
        "        return super().save()\n"
    )
    subclasses = (
        replace(OWNER, qualified_name="pkg.models::Model", name="Model", start_line=5),
        replace(
            OWNER, qualified_name="pkg.user::User", name="User", path="pkg/user.py", start_line=3
        ),
    )
    labels = _member(
        "",
        family=Family(OWNER, subclasses, (), (), (), (), True),
        files={"pkg/models.py": models, "pkg/user.py": user},
        includes={"pkg/user.py": frozenset({"pkg/models.py"})},
    )
    assert labels == {
        ("pkg/models.py", 2): "edit",
        ("pkg/models.py", 4): "dynamic_dispatch",
        ("pkg/user.py", 3): "override_family",
        ("pkg/user.py", 5): "dynamic_dispatch",
    }


def test_an_incomplete_family_leaves_the_familys_receivers_to_check() -> None:
    # a subclass past the family read may have a mixin whose `save` comes first, or
    # override `save` itself
    sub = replace(OWNER, qualified_name="pkg.models::Sub", name="Sub", start_line=7)
    labels = _member("", family=Family(OWNER, (sub,), (), (), (), (), False))
    assert labels == {
        ("pkg/models.py", 2): "edit+override_family",
        ("pkg/models.py", 6): "edit",
        **{("pkg/models.py", n): "dynamic_dispatch" for n in (3, 9, 11, 13)},
    }


@pytest.mark.parametrize("bases", ["Owner", "Owner, Generic[T]", "Mid", "Sub, Mid"])
def test_a_subclass_of_family_and_allowlisted_bases_reaches_the_owner(bases: str) -> None:
    models = (
        "class Owner:\n"
        "    def save(self): pass\n"
        "class Mid(Owner):\n"
        "    pass\n"
        "class Sub(Mid):\n"
        "    pass\n"
        f"class Leaf({bases}):\n"
        "    def go(self):\n"
        "        return self.save(), super().save()\n"
    )
    family = Family(
        OWNER,
        tuple(
            replace(OWNER, qualified_name=f"pkg.models::{n}", name=n, start_line=line)
            for n, line in (("Mid", 3), ("Sub", 5), ("Leaf", 7))
        ),
        (),
        (),
        (),
        (),
        True,
    )
    labels = _member("", family=family, files={"pkg/models.py": models})
    # `super().save()` is renamed in a direct subclass of the owner only
    line9 = "edit" if "Owner" in bases else "dynamic_dispatch+edit"
    assert labels == {("pkg/models.py", 2): "edit", ("pkg/models.py", 9): line9}


def test_a_fields_name_in_a_class_bodys_attribute_list_is_left_to_check() -> None:
    field = Def("pkg.models::Owner::size", "size", "field", "pkg/models.py", 5, 5, ("t",))
    source = (
        "class Owner:\n"
        "    __slots__ = ('size', 'name')\n"
        "    __match_args__ = ('size',)\n"
        "    def __init__(self):\n"
        "        self.size = 0\n"
        "class Other:\n"
        "    __slots__ = {'size': 'how big'}\n"
        "__slots__ = 'size'\n"
    )
    labels, _ = _run(
        {"pkg/models.py": source},
        _ix(field, family=Family(OWNER, (), (), (), (), (), True)),
        owner="Owner",
    )
    assert labels == {
        ("pkg/models.py", 2): "name_in_string",
        ("pkg/models.py", 3): "name_in_string",
        ("pkg/models.py", 5): "edit",
        ("pkg/models.py", 7): "name_in_string",
        ("pkg/models.py", 8): "mention",  # a module's, which lists no attribute
    }


def test_a_field_set_by_keyword_is_left_to_check() -> None:
    field = Def("pkg.models::Owner::size", "size", "field", "pkg/models.py", 2, 2, ("t",))
    files = {"pkg/models.py": "class Owner:\n    size = 0\n", "app/use.py": "Owner(size=1)\n"}
    labels, _ = _run(
        files, _ix(field, family=Family(OWNER, (), (), (), (), (), True)), owner="Owner"
    )
    assert labels == {("pkg/models.py", 2): "edit", ("app/use.py", 1): "keyword_argument"}


@pytest.mark.parametrize("generic", ["", "[T]"])  # a method's type parameters lie between
def test_an_instance_attribute_is_placed_at_its_self_assignment(generic: str) -> None:
    field = Def("pkg.models::Owner::size", "size", "field", "pkg/models.py", 3, 3, ("t",))
    source = (
        f"class Owner:\n    def __init__{generic}(self):\n        self.size = 0\n"
        f"    def n{generic}(self):\n        return self.size\n"
    )
    labels, found = _run(
        {"pkg/models.py": source},
        _ix(field, family=Family(OWNER, (), (), (), (), (), True)),
        owner="Owner",
    )
    assert found.variables == frozenset()
    assert labels == {("pkg/models.py", 3): "edit", ("pkg/models.py", 5): "edit"}


def test_a_nested_target_is_renamed_in_its_own_file_only() -> None:
    inner = Def("pkg.m::outer::Foo", "Foo", "function", "pkg/m.py", 2, 3, ("t",))
    files = {
        "pkg/m.py": "def outer():\n    def Foo(): pass\n    return Foo()  # Foo\nFoo = 1\n",
        "app/use.py": "from pkg.m import Foo\nFoo()  # Foo\n",
    }
    labels, found = _run(files, _ix(inner))
    assert found.scope == "nested"
    assert labels == {
        ("pkg/m.py", 2): "edit",
        ("pkg/m.py", 3): "edit+mention",
        ("app/use.py", 2): "mention",
    }
    # another file that could not be read cannot name it either
    facts = _parse(files, ("Foo", "Bar"))
    facts["big.py"] = failed_facts("big.py", "b", "python", ("Foo", "Bar"), "too_large")
    assert _bind(_ix(inner), facts).unresolved == []
    # `typing.get_type_hints(make)` reads the module's `Node`, a type checker the class
    node = Def("pkg.b::build::Node", "Node", "class", "pkg/b.py", 2, 2, ("t",))
    source = (
        'def build():\n    class Node: pass\n    def make() -> "Node":\n        return Node()\n'
    )
    labels, _ = _run({"pkg/b.py": source}, _ix(node))
    assert labels == {
        ("pkg/b.py", 2): "edit",
        ("pkg/b.py", 3): "annotation_string",
        ("pkg/b.py", 4): "edit",
    }


def test_a_nested_type_made_by_a_call_is_renamed_in_the_call_too() -> None:
    made = Def("pkg.m::outer::Foo", "Foo", "variable", "pkg/m.py", 2, 2, ("t",))
    files = {
        "pkg/m.py": 'def outer():\n    Foo = namedtuple("Foo", "x")\n',
        "app/use.py": 'Point = namedtuple("Foo", "x")\n',  # only its own file names it
    }
    labels, _ = _run(files, _ix(made))
    assert labels == {("pkg/m.py", 2): "edit", ("app/use.py", 1): "mention"}


def test_no_declaration_in_the_definition_file_is_no_placement() -> None:
    facts = _parse({"pkg/models.py": "Foo = 1\n"}, ("Foo", "Bar"))
    assert place(_ix(FOO), facts) is None


# The certainty gate: one test per disqualifier, each a site and never an edit.


@pytest.mark.parametrize(
    "rebind",
    [
        "Foo = wrap(Foo)\n",
        "from pkg.compat import Foo\n",
        "for Foo in plugins:\n    pass\n",
        "with make() as Foo:\n    pass\n",
        "try:\n    pass\nexcept Exception as Foo:\n    pass\n",
        "del Foo\n",
        "def install():\n    global Foo\n    Foo = impl\n",
        "def Foo():\n    pass\n",
        "(Foo := make())\n",
        "match x:\n    case Foo:\n        pass\n",
    ],
)
def test_any_other_binding_of_the_targets_variable_leaves_it_to_the_agent(rebind: str) -> None:
    # `pkg.models.Foo` may be what the other binding leaves, which its importers read
    files = {
        "pkg/models.py": f"{MODELS}{rebind}",
        "app/use.py": "from pkg.models import Foo\nFoo()\n",
    }
    labels, found = _run(files, _ix(FOO, includes=USES_MODELS))
    assert found.decls == {("pkg/models.py", 0)}
    assert {v for (path, _), v in labels.items() if path == "pkg/models.py"} == {"rebound_name"}
    assert {k: v for k, v in labels.items() if k[0] == "app/use.py"} == {
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }


@pytest.mark.parametrize(
    ("kind", "source", "lines"),
    [
        (
            "function",
            "def outer():\n    def Foo(): pass\n    def inner():\n        nonlocal Foo\n"
            "        Foo = other\n",
            (2, 4, 5),
        ),
        ("class", "def outer(Foo=None):\n    class Foo: pass\n", (1, 2)),
    ],
)
def test_a_nonlocal_or_a_parameter_binding_a_nested_target_leaves_it_to_the_agent(
    kind: str, source: str, lines: tuple[int, ...]
) -> None:
    inner = Def("pkg.m::outer::Foo", "Foo", kind, "pkg/m.py", 2, 2, ("t",))
    labels, found = _run({"pkg/m.py": source}, _ix(inner))
    assert found.scope == "nested"
    assert labels == {("pkg/m.py", n): "rebound_name" for n in lines}


def test_a_fixture_request_its_function_binds_again_is_left_to_check() -> None:
    files = {
        "tests/conftest.py": CONFTEST,
        "tests/test_a.py": "def test_a(db):\n    db = db.clone()\n    assert db\n",
    }
    labels, _ = _run(files, _ix(FIXTURE, edges_at={("tests/test_a.py", 1): (FX_EDGE,)}))
    assert _lines(labels, "tests/test_a.py") == dict.fromkeys((1, 2, 3), "rebound_name")


@pytest.mark.parametrize("helpers", ["globals().update(PLUGINS)\n", "def helper(): pass\n"])
def test_a_free_read_only_a_star_import_supplies_is_left_to_check(helpers: str) -> None:
    # facts see neither `__all__` nor `globals()`: `Foo` may be what PLUGINS holds, and
    # with one star import, `__all__` may leave it to a builtin
    files = {
        "pkg/models.py": MODELS,
        "pkg/helpers.py": helpers,
        "app/one.py": "from pkg.models import *\nFoo()\n",
        "app/two.py": "from pkg.models import *\nfrom pkg.helpers import *\nFoo()\n",
    }
    includes = {p: frozenset({FOO.path, "pkg/helpers.py"}) for p in ("app/one.py", "app/two.py")}
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("app/one.py", 2): "star_import",
        ("app/two.py", 3): "star_import",
    }


def test_a_module_receiver_beside_any_star_import_is_left_to_check() -> None:
    # facts read what pkg.helpers binds only under the searched names: it may bind
    # `models` after the import does
    assert _use("from pkg import models\nfrom pkg.helpers import *\nmodels.Foo()\n") == {
        3: "star_import"
    }


@pytest.mark.parametrize(
    "rebinds",
    [
        "globals().update(PLUGINS)\n",
        "exec(SOURCE)\n",
        'globals()["x"] = 1\n',
        "install_plugins(globals())\n",
    ],
)
def test_a_module_that_rebinds_its_globals_by_a_computed_name_proves_no_binding(
    rebinds: str,
) -> None:
    # PLUGINS may rebind `Foo`, which the importers then read
    files = {
        "pkg/models.py": f"{MODELS}{rebinds}Foo()\n",
        "app/use.py": "from pkg.models import Foo\nFoo()\n",
        "app/two.py": f"from pkg.models import Foo\n{rebinds}Foo()\n",
    }
    includes = {p: frozenset({FOO.path}) for p in ("app/use.py", "app/two.py")}
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "dynamic_scope",
        ("pkg/models.py", 4): "dynamic_scope",
        **{(p, n): "unbound_import" for p, n in [("app/use.py", 1), ("app/use.py", 2)]},
        **{(p, n): "unbound_import" for p, n in [("app/two.py", 1), ("app/two.py", 3)]},
    }


def test_a_star_import_beside_the_definition_leaves_the_target_to_the_agent() -> None:
    # the star import runs last: `pkg.models.Foo` is compat's class, which a star import
    # of pkg.models may supply beside another binding of the name
    files = {
        "pkg/models.py": f"{MODELS}from pkg.compat import *\n",
        "pkg/compat.py": "class Foo: pass\n",
        "app/use.py": "from pkg.models import Foo\nFoo()\nimport pkg.models\npkg.models.Foo()\n"
        'patch("pkg.models.Foo")\n',
        "app/star.py": "try:\n    from pkg.models import *\nexcept ImportError:\n    Foo = None\n",
    }
    includes = {
        "pkg/models.py": frozenset({"pkg/compat.py"}),
        "app/use.py": frozenset({"pkg/models.py"}),
        "app/star.py": frozenset({"pkg/models.py"}),
    }
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "star_import",
        **{("app/use.py", n): "unbound_import" for n in (1, 2, 4)},
        ("app/use.py", 5): "name_in_string",
        ("app/star.py", 4): "star_import",
    }


def test_a_star_import_beside_the_owner_leaves_its_class_to_the_agent() -> None:
    # `Owner` may be compat's after the star import, here and for importers; its methods'
    # `self` is the class statement's (with no subclass in the family, whose base `Owner`
    # the star import may bind too). The index's edges, which bind `Owner.save` to the
    # target, do not overrule the module set
    models = f"{MEMBER_MODELS}from pkg.compat import *\nOwner.save(x)\n"
    use = "from pkg.models import Owner\nOwner.save(x)\n"
    edges = {(path, line): (CALL,) for path, line in (("pkg/models.py", 15), ("app/use.py", 2))}
    files = {"pkg/models.py": models, "pkg/compat.py": "class Owner: pass\n"}
    family = Family(OWNER, (), (), (), (), (), True)
    labels = _member(use, family=family, files=files, edges_at=edges)
    assert labels[("pkg/models.py", 3)] == "edit"
    assert labels[("pkg/models.py", 15)] == "star_import"
    assert labels[("app/use.py", 2)] == "unbound_import"


LOST_OWNER = {"pkg/models.py": f"{MEMBER_MODELS}from pkg.compat import *\n"}


@pytest.mark.parametrize(
    ("use", "files", "line", "cause"),
    [
        # a star import may bind the root, its type's root, or a root bound nowhere
        (
            "from pkg.models import Owner as O\nfrom other import *\nO.save(x)\n",
            {},
            3,
            "star_import",
        ),
        ("import pkg.models as m\nfrom other import *\nm.Owner.save(x)\n", {}, 3, "star_import"),
        (
            "from pkg.models import Owner\nfrom pkg.helpers import *\nOwner.save(x)\n",
            {},
            3,
            "star_import",
        ),
        (
            "from pkg.models import Owner\nfrom other import *\nx = Owner()\nx.save()\n",
            {},
            4,
            "star_import",
        ),
        ("from other import *\nOwner.save(x)\n", {}, 2, "star_import"),
        ("from other import *\ndef f():\n    x = Owner()\n    x.save()\n", {}, 4, "star_import"),
        # the owner through a binding the module set left unproven
        ("from pkg.models import Owner\nx = Owner()\nx.save()\n", LOST_OWNER, 3, "unbound_import"),
        ("from pkg.models import Owner as O\nO.save(x)\n", LOST_OWNER, 2, "dynamic_dispatch"),
        ("import pkg.models as m\nm.Owner.save(x)\n", LOST_OWNER, 2, "dynamic_dispatch"),
        # a root past the cap, whose bindings were not read
        (
            "import pkg.models as m\n"
            + "".join(f"r{i}.save()\n" for i in range(MAX_RECEIVER_ROOTS))
            + "m.Owner.save(x)\n",
            {},
            MAX_RECEIVER_ROOTS + 2,
            "dynamic_dispatch",
        ),
    ],
)
def test_an_edge_never_overrules_a_receiver_the_parse_cannot_prove(
    use: str, files: dict[str, str], line: int, cause: str
) -> None:
    labels = _member(use, files=files, edges_at={("app/use.py", line): (CALL,)})
    assert labels[("app/use.py", line)] == cause


def test_an_edge_never_overrules_an_owner_its_definition_file_binds_again() -> None:
    models = f"{MEMBER_MODELS}Owner = wrap(Owner)\nOwner.save(x)\n"
    labels = _member("", files={"pkg/models.py": models}, edges_at={("pkg/models.py", 15): (CALL,)})
    assert labels[("pkg/models.py", 2)] == "edit"
    assert labels[("pkg/models.py", 15)] == "dynamic_dispatch"
    # Sub's base `Owner` is that variable too: it may be what `wrap` made of the class
    assert labels[("pkg/models.py", 3)] == "dynamic_dispatch"
    assert labels[("pkg/models.py", 7)] == "override_family"


STUB_FOO = Def("pkg.models.__stub__::Foo", "Foo", "class", "pkg/models.pyi", 1, 1, ("s",))
STUB_USE = 'from pkg.models import Foo\nFoo()\npatch("pkg.models.Foo")\n'


def test_a_stub_twin_without_a_declaration_of_its_own_is_not_traced() -> None:
    # pkg/models.py hands out a native module's names, which no fact reads, and a string
    # names the module as it runs, never its stub
    files = {
        "pkg/models.pyi": "class Foo: ...\n",
        "pkg/models.py": "from pkg._native import *\n",
        "app/use.py": STUB_USE,
    }
    labels, _ = _run(files, _ix(STUB_FOO, includes=USES_MODELS))
    assert labels == {
        ("pkg/models.pyi", 1): "edit",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
        ("app/use.py", 3): "name_in_string",
    }


def test_a_stub_folded_into_the_target_is_placed_by_its_own_kind() -> None:
    files = {
        "pkg/models.pyi": "class Foo: ...\n",
        "pkg/models.py": "Foo = _native.Foo\n",
        "app/use.py": STUB_USE,
    }
    module = Def("pkg.models::Foo", "Foo", "variable", "pkg/models.py", 1, 1, ("t",))
    ix = replace(_ix(module, includes=USES_MODELS), target=(module, STUB_FOO))
    labels, _ = _run(files, ix)
    assert labels == {
        ("pkg/models.pyi", 1): "edit",
        ("pkg/models.py", 1): "edit",
        **{("app/use.py", n): "edit" for n in (1, 2, 3)},
    }


CONFIG = Def("pkg.a::Config", "Config", "class", "pkg/a.py", 1, 1, ("t",))


@pytest.mark.parametrize("own", ["from .a import *\n", "from .a import Config\n"])
@pytest.mark.parametrize(
    "other", ["class Config: pass\n", "def helper(): pass\n", "globals().update(PLUGINS)\n"]
)
def test_a_barrel_with_a_second_star_import_re_exports_nothing(own: str, other: str) -> None:
    # `pkg.Config` is b's when b binds one, which facts cannot see through `globals()`
    files = {
        "pkg/a.py": "class Config: pass\n",
        "pkg/b.py": other,
        "pkg/__init__.py": f"{own}from .b import *\n",
        "app/use.py": "from pkg import Config\nConfig()\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/a.py", "pkg/b.py"}),
        "app/use.py": frozenset({"pkg/__init__.py"}),
    }
    labels, _ = _run(files, _ix(CONFIG, includes=includes))
    expected = {
        ("pkg/a.py", 1): "edit",
        ("app/use.py", 1): "unbound_import",
        ("app/use.py", 2): "unbound_import",
    }
    if "import Config" in own:
        expected["pkg/__init__.py", 1] = "unbound_import"
    assert labels == expected


def test_a_dotted_string_names_the_target_only_through_its_definitions_module() -> None:
    # a barrel and an importer of the target hand it out, and may bind it again
    files = {
        "pkg/models.py": MODELS,
        "pkg/__init__.py": "from .models import Foo\n",
        "app/views.py": "from pkg.models import Foo\n",
        "tests/t.py": 'patch("pkg.models.Foo")\npatch("pkg.Foo")\npatch("app.views.Foo")\n',
    }
    includes = {"pkg/__init__.py": frozenset({FOO.path}), "app/views.py": frozenset({FOO.path})}
    labels, _ = _run(files, _ix(FOO, includes=includes))
    assert labels == {
        ("pkg/models.py", 1): "edit",
        ("pkg/__init__.py", 1): "edit",
        ("app/views.py", 1): "edit",
        ("tests/t.py", 1): "edit",
        ("tests/t.py", 2): "name_in_string",
        ("tests/t.py", 3): "name_in_string",
    }


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # `get_type_hints` reads the module's `Foo`, a type checker the class's or the
        # function's
        (
            "from pkg.models import Foo\nclass Form:\n    class Foo: ...\n"
            '    def build(self) -> "Foo": ...\n',
            {1: "edit", 4: "annotation_string"},
        ),
        (
            'from pkg.models import Foo\ndef f():\n    Foo = make()\n    x: "Foo" = Foo\n',
            {1: "edit", 4: "annotation_string"},
        ),
        (
            "from other import Foo\ndef make():\n    from pkg.models import Foo\n"
            '    def handler(x: "Foo"): ...\n',
            {3: "edit", 4: "annotation_string"},
        ),
        (
            'from pkg.models import Foo\nclass Form:\n    def build(self) -> "Foo": ...\n',
            {1: "edit", 3: "annotation_string"},
        ),
        # both read another `Foo`
        ('from other import Foo\ndef f(x: "Foo"): ...\n', {}),
    ],
)
def test_a_string_annotation_off_module_scope_is_left_to_check(
    source: str, expected: dict[int, str]
) -> None:
    assert _use(source) == expected


@pytest.mark.parametrize(
    ("use", "line"),
    [
        # a closure reads the binding of the function around it late
        (
            "from pkg.models import Owner\ndef outer():\n    x = Owner()\n"
            "    def inner():\n        return x.save()\n",
            5,
        ),
        (
            "from pkg.models import Owner\ndef outer():\n    x = Owner()\n"
            "    return lambda: x.save()\n",
            4,
        ),
        ("def outer():\n    import pkg.models as m\n    return lambda: m.Owner.save(1)\n", 3),
    ],
)
def test_a_receiver_bound_in_a_function_around_its_closure_is_left_to_check(
    use: str, line: int
) -> None:
    labels = _member(use)
    assert labels[("app/use.py", line)] == "dynamic_dispatch"


def test_super_in_a_def_nested_in_a_method_is_left_to_check() -> None:
    nested = "    def later(self):\n        def cb():\n            return super().save()\n"
    labels = _member("", files={"pkg/models.py": MEMBER_MODELS + nested})
    assert labels[("pkg/models.py", 16)] == "dynamic_dispatch"


def test_an_instance_receiver_in_a_family_with_another_base_is_left_to_check() -> None:
    # a typed `x` may be a Leaf, whose method order puts Mixin's `save` first, while the
    # owner class itself reads its own
    use = (
        "from pkg.models import Owner\ndef f(x: Owner):\n    x.save()\nOwner.save(x)\n"
        "Owner().save()\n"
    )
    family = Family(OWNER, (MID, LEAF), (), (), (), (), True)
    labels = _member(use, family=family, files={"pkg/models.py": MIXED_MODELS})
    assert {k[1]: v for k, v in labels.items() if k[0] == "app/use.py"} == {
        3: "dynamic_dispatch",
        4: "edit",
        5: "edit",
    }


# Hand-built facts for the roles only the JavaScript walker writes.

_SCOPE = Scope(0, "module", -1, 0, 0, 1, "", -1, "", False, False, (), False)
_VAR = Variable(0, "Foo", 0, ("const",), (0,), (), "", False, False, False)
_OCC = Occ(1, 0, 3, "Foo", "decl", 0, 0, "", -1, False, "", "", 0)
TS_FOO = Def("src.m::Foo", "Foo", "const", "src/m.ts", 1, 1, ("t",))
NO_MODULES = ModuleSet(*(frozenset(),) * 9, ())


def _js_sites(
    occs: list[Occ],
    *,
    target: Def = TS_FOO,
    family: Family | None = None,
    modules: ModuleSet = NO_MODULES,
    scopes: tuple[Scope, ...] = (_SCOPE,),
    variables: tuple[Variable, ...] = (_VAR,),
) -> Sites:
    """`target`, declared by the first occurrence of `src/m.ts`, bound over `occs`."""
    ff = FileFacts(
        "src/m.ts",
        "b",
        "typescript",
        ("Foo", "Bar"),
        "ok",
        False,
        scopes,
        variables,
        tuple(occs),
        (),
        (),
    )
    ix = _ix(target, family=family)
    found = place(ix, {"src/m.ts": ff})
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed)  # Python's: no import is resolved
    return bind(found, ix, {"src/m.ts": ff}, {"src/m.ts"}, {}, modules, resolve, "Bar")


def _js(occs: list[Occ], **kw: Any) -> dict[int, str]:
    """Line -> its label, from `_js_sites`."""
    return {line: v for (_, line), v in _labels(_js_sites(occs, **kw)).items()}


def test_javascript_roles() -> None:
    shorthand = replace(_OCC, line=2, role="shorthand")
    commonjs = replace(_OCC, line=3, role="commonjs", var=-1)
    key = replace(_OCC, line=4, role="key", var=-1)
    occs = [_OCC, shorthand, commonjs, key]
    assert _js(occs) == {1: "edit", 2: "edit", 3: "commonjs_module"}
    assert _js_sites(occs).edits["src/m.ts"][1] == (2, 0, 3, "Foo: Bar")  # the object key stays


def test_a_re_export_is_renamed_when_it_re_exports_the_target() -> None:
    reexport = replace(_OCC, line=2, role="reexport_spec", var=-1, spec="./m")
    marked = replace(NO_MODULES, reexports=frozenset({("src/m.ts", 1)}))
    assert _js([_OCC, reexport], modules=marked) == {1: "edit", 2: "edit"}
    assert _js([_OCC, reexport]) == {1: "edit"}  # another module's


SHAPE = Scope(1, "class", 0, 0, 0, 1, "Shape", -1, "", False, False, (), False)
AREA = Def("src.m::Shape::area", "area", "property", "src/m.ts", 2, 2, ("t",))


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("interface", {2: "edit", 3: "structural_member"}), ("class", {2: "edit"})],
)
def test_an_object_key_may_implement_an_interfaces_member(
    kind: str, expected: dict[int, str]
) -> None:
    decl = replace(_OCC, line=2, name="area", scope=1)
    key = replace(_OCC, line=3, name="area", role="key", var=-1)
    owner = Def("src.m::Shape", "Shape", kind, "src/m.ts", 1, 3, ("s",))
    labels = _js(
        [decl, key],
        target=AREA,
        family=Family(owner, (), (), (), (), (), True),
        scopes=(_SCOPE, SHAPE),
        variables=(replace(_VAR, name="area", scope=1, kinds=("member",)),),
    )
    assert labels == expected


def test_this_reaches_the_method_through_arrow_functions_only() -> None:
    method = Scope(2, "function", 1, 0, 0, 2, "save", 0, "this", False, False, (), False)
    arrow = Scope(3, "function", 2, 0, 0, 3, "", -1, "", True, False, (), False)
    function = Scope(4, "function", 2, 0, 0, 4, "", -1, "", False, False, (), False)
    owner = Def("src.m::Owner", "Owner", "class", "src/m.ts", 1, 5, ("own",))
    this = replace(_OCC, name="save", role="member", var=-1, receiver="this")
    labels = _js(
        [
            replace(_OCC, line=2, name="save", scope=1),
            replace(this, line=3, scope=3),
            replace(this, line=4, scope=4),
        ],
        target=Def("src.m::Owner::save", "save", "method", "src/m.ts", 2, 4, ("t",)),
        family=Family(owner, (), (), (), (), (), True),
        scopes=(_SCOPE, replace(SHAPE, owner="Owner"), method, arrow, function),
        variables=(replace(_VAR, name="save", scope=1, kinds=("member",)),),
    )
    assert labels == {2: "edit", 3: "edit", 4: "dynamic_dispatch"}


def test_a_name_both_a_type_and_a_value_declare_or_a_dynamic_scope_keeps_the_file() -> None:
    typed = replace(_VAR, id=1, kinds=("interface",), decls=(1,), type_only=True)
    valued = replace(_VAR, value_only=True)
    rebound = _js([_OCC, replace(_OCC, line=2, var=1)], variables=(valued, typed))
    assert rebound == {1: "rebound_name"}  # line 2 reads the type, another variable
    inner = Scope(1, "function", 0, 0, 0, 2, "f", -1, "", False, True, (), False)
    dynamic = _js([_OCC, replace(_OCC, line=2, role="ref", scope=1)], scopes=(_SCOPE, inner))
    assert dynamic == {1: "file_not_edited", 2: "dynamic_scope"}
