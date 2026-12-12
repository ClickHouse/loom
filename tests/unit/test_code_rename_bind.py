"""Pass B: every occurrence of the old name becomes an edit, an unresolved site with its
cause, a mention, or nothing. Python sources are parsed; the roles only a JavaScript
parse writes are tested on hand-built facts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.bind import Placement, Sites, bind, place
from server.code.domain.rename.facts import (
    FileFacts,
    Occ,
    Scope,
    Variable,
    failed_facts,
    file_facts,
)
from server.code.domain.rename.index_facts import Def, EdgeHit, Family, IndexFacts
from server.code.domain.rename.modules import ModuleSet, module_set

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
    base = IndexFacts((target,), (target,), (), {}, {}, frozenset(), frozenset(), None, ())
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
    names = (head.name, "Bar", owner) if owner else (head.name, "Bar")
    facts = _parse(files, names)
    found = place(ix, facts)
    assert found is not None
    defined = {ix.family.owner.path} if owner and ix.family else {d.path for d in ix.target}
    modules = module_set(owner or head.name, defined, facts, ix.includes)
    return _labels(bind(found, ix, facts, states or {}, modules, "Bar")), found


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
        ("import pkg.models as pm\npm.Foo()\n", {2: "edit"}),
        ("import pkg.models\npkg.models.Foo\n", {2: "edit"}),
        ("from pkg import models\nmodels.Foo\n", {2: "edit"}),
        ("from .gone import Foo\nFoo()\n", {1: "unbound_import", 2: "unbound_import"}),
        ("import importlib\nm = importlib.import_module(x)\nm.Foo\n", {3: "dynamic_dispatch"}),
        ("x.Foo\nFoo = 1\nFoo\n", {}),  # another variable, and a member of another object
        ("from pkg.models import *\nFoo()\n", {2: "edit"}),
        ("from pkg.models import *\nfrom other import *\nFoo()\n", {3: "star_import"}),
        ("Foo()\n", {}),  # free, with no star import to supply it
        ('patch("pkg.models.Foo")\npatch("pkg.other.Foo")\n', {1: "edit", 2: "mention"}),
        (
            'from pkg.models import Foo\ndef f(x: "Foo", y: "list[Foo]"): pass\n',
            {1: "edit", 2: "annotation_string+edit"},
        ),
        ('def f(x: "Foo"): pass\nFoo = 1\n', {}),  # the module's own Foo is another
        (
            'getattr(m, "Foo")\nglobals()["Foo"]\nprint("Foo")  # Foo\n',
            {1: "name_in_string", 2: "name_in_string", 3: "mention"},
        ),
        ("f(Foo=1)\n@pytest.mark.usefixtures('Foo')\ndef test(): pass\n", {2: "mention"}),
    ],
)
def test_a_module_targets_occurrences(source: str, expected: dict[int, str]) -> None:
    assert _use(source) == expected


def test_an_all_entry_is_renamed_in_a_file_that_re_exports_the_target() -> None:
    files = {
        "pkg/models.py": MODELS,
        "pkg/__init__.py": 'from .models import *\n__all__ = ["Foo"]\n',
        "app/use.py": '__all__ = ["Foo"]\n',
    }
    labels, _ = _run(files, _ix(FOO, includes={"pkg/__init__.py": frozenset({"pkg/models.py"})}))
    assert labels == {("pkg/models.py", 1): "edit", ("pkg/__init__.py", 2): "edit"}


def _edge(
    to: str, line: int, *, tier: str = "treesitter", conf: float = 1.0, kind: str = "calls"
) -> dict:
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


@pytest.mark.parametrize(
    ("state", "cause"),
    [("changed", "changed_since_index"), ("index_stale", "index_stale_file")],
)
def test_a_changed_or_stale_file_keeps_no_edits(state: str, cause: str) -> None:
    files = {"pkg/models.py": MODELS, "app/use.py": "from pkg.models import Foo\nFoo()  # Foo\n"}
    labels, _ = _run(files, _ix(FOO, includes=USES_MODELS), states={"app/use.py": state})
    assert labels[("app/use.py", 1)] == cause
    assert labels[("app/use.py", 2)] == f"{cause}+mention"


def test_a_file_that_does_not_parse_cleanly_or_at_all_is_left_to_the_editor() -> None:
    files = {"pkg/models.py": MODELS, "app/use.py": "from pkg.models import Foo\nFoo(]\n"}
    labels, _ = _run(files, _ix(FOO, includes=USES_MODELS))
    assert set(labels.values()) - {"edit"} == {"parse_failed"}
    assert labels[("pkg/models.py", 1)] == "edit"
    facts = _parse({"pkg/models.py": MODELS}, ("Foo", "Bar"))
    facts["big.py"] = failed_facts("big.py", "b", "python", ("Foo", "Bar"), "too_large")
    found = place(_ix(FOO), facts)
    assert found is not None
    sites = bind(found, _ix(FOO), facts, {}, module_set("Foo", {FOO.path}, facts, {}), "Bar")
    assert sites.unresolved == [("big.py", 0, "file_too_large")]


FIXTURE = Def("tests.conftest::db", "db", "fixture", "tests/conftest.py", 2, 3, ("fx",))
CONFTEST = "@pytest.fixture\ndef db():\n    return 1\n"


@pytest.mark.parametrize(
    ("confidence", "expected"),
    [
        (1.0, {2: "edit", 3: "edit"}),
        (0.8, {2: "edit", 3: "edit"}),
        (0.6, {2: "weak_binding", 3: "weak_binding"}),
        (None, {2: "weak_binding", 3: "weak_binding"}),  # a test's parameter, no edge
    ],
)
def test_a_fixtures_requests_follow_its_edges(
    confidence: float | None, expected: dict[int, str]
) -> None:
    files = {
        "tests/conftest.py": CONFTEST,
        "tests/test_a.py": "@pytest.mark.usefixtures('db')\ndef test_a(db):\n    assert db\n",
    }
    hit = EdgeHit("fx", "t", "fixture_use", "treesitter", confidence or 0.0)
    edges = {("tests/test_a.py", 2): (hit,)} if confidence is not None else {}
    labels, _ = _run(files, _ix(FIXTURE, edges_at=edges))
    assert labels.pop(("tests/test_a.py", 1)) == "edit"  # the usefixtures mark
    assert {k[1]: v for k, v in labels.items() if k[0] == "tests/test_a.py"} == expected


def test_a_fixture_named_by_its_decorator_renames_only_its_function() -> None:
    files = {
        "tests/conftest.py": '@pytest.fixture(name="db")\ndef db():\n    return 1\n',
        "tests/test_a.py": "@pytest.mark.usefixtures('db')\ndef test_a(db):\n    assert db\n",
    }
    hit = EdgeHit("fx", "t", "fixture_use", "treesitter", 1.0)
    labels, found = _run(files, _ix(FIXTURE, edges_at={("tests/test_a.py", 2): (hit,)}))
    assert found.fixture_name == "db"
    assert labels == {
        ("tests/conftest.py", 1): "mention",
        ("tests/conftest.py", 2): "edit",
        ("tests/test_a.py", 1): "mention",
    }


OWNER = Def("pkg.models::Owner", "Owner", "class", "pkg/models.py", 1, 9, ("own",))
SAVE = Def("pkg.models::Owner::save", "save", "function", "pkg/models.py", 2, 3, ("t",))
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
)


def _member(use: str, *, family: Family | None = None, **kw: object) -> dict[tuple[str, int], str]:
    family = family or Family(
        OWNER,
        (replace(OWNER, qualified_name="pkg.models::Sub", name="Sub", start_line=7),),
        (),
        (),
        (),
        (),
    )
    ix = _ix(SAVE, family=family, includes=USES_MODELS, **kw)
    labels, found = _run({"pkg/models.py": MEMBER_MODELS, "app/use.py": use}, ix, owner="Owner")
    assert found.scope == "member" and found.owner == "Owner"
    return labels


def test_a_member_targets_definition_file() -> None:
    labels = _member("")
    assert labels == {("pkg/models.py", n): "edit" for n in (2, 3, 6, 9)}


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("from pkg.models import Owner\nOwner.save(x)\n", {2: "edit"}),
        ("import pkg.models\npkg.models.Owner.save(x)\n", {2: "edit"}),
        ("from pkg.models import Owner\nx = Owner()\nx.save()\n", {3: "edit"}),
        ("from pkg.models import Owner\ndef f(x: Owner):\n    x.save()\n", {3: "edit"}),
        ("x = []\nx.save()\nclass Other: pass\n", {}),  # a builtin's member
        ("def run(x):\n    x.save()\n", {2: "dynamic_dispatch"}),
        (
            'getattr(x, "save")\npatch("pkg.models.Owner.save")\n"save"\n',
            {1: "name_in_string", 2: "edit", 3: "mention"},
        ),
        ("f(save=1)\n", {}),  # a method target: keyword arguments are another function's
    ],
)
def test_a_member_targets_uses(use: str, expected: dict[int, str]) -> None:
    labels = _member(use)
    assert {k[1]: v for k, v in labels.items() if k[0] == "app/use.py"} == expected


def test_a_member_on_another_class_that_defines_the_name_is_not_the_target() -> None:
    other = Def("app.use::Other::save", "save", "function", "app/use.py", 3, 3, ("o",))
    use = "class Other:\n    pass\nx = Other()\nx.save()\n"
    labels = _member(use, same_name=(SAVE, other))
    assert ("app/use.py", 4) not in labels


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


def test_an_override_family_and_an_external_base_are_reported() -> None:
    elsewhere = Def("lib::Base::save", "save", "function", "lib.py", 4, 4, ("b",))
    family = Family(OWNER, (), (), ("Remote", "object"), (), (elsewhere,))
    labels = _member("", family=family)
    assert labels[("pkg/models.py", 3)] == "override_family"  # self.save in the owner
    assert labels[("lib.py", 4)] == "override_family"
    assert labels[("pkg/models.py", 2)] == "edit+external_base"
    allowed = _member("", family=Family(OWNER, (), (), ("object", "abc.ABC"), (), ()))
    assert "external_base" not in allowed.values()


def test_a_field_set_by_keyword_is_left_to_check() -> None:
    field = Def("pkg.models::Owner::size", "size", "field", "pkg/models.py", 2, 2, ("t",))
    files = {"pkg/models.py": "class Owner:\n    size = 0\n", "app/use.py": "Owner(size=1)\n"}
    labels, _ = _run(files, _ix(field, family=Family(OWNER, (), (), (), (), ())), owner="Owner")
    assert labels == {("pkg/models.py", 2): "edit", ("app/use.py", 1): "keyword_argument"}


def test_an_instance_attribute_is_placed_at_its_self_assignment() -> None:
    field = Def("pkg.models::Owner::size", "size", "field", "pkg/models.py", 3, 3, ("t",))
    source = "class Owner:\n    def __init__(self):\n        self.size = 0\n    def n(self):\n        return self.size\n"
    labels, found = _run(
        {"pkg/models.py": source},
        _ix(field, family=Family(OWNER, (), (), (), (), ())),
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


def test_no_declaration_in_the_definition_file_is_no_placement() -> None:
    facts = _parse({"pkg/models.py": "Foo = 1\n"}, ("Foo", "Bar"))
    assert place(_ix(FOO), facts) is None


# Hand-built facts for the roles only the JavaScript walker writes.

_SCOPE = Scope(0, "module", -1, 0, 0, 1, "", -1, "", False, False, ())
_VAR = Variable(0, "Foo", 0, ("const",), (0,), "", "", "", False, False, False, "")
_OCC = Occ(1, 0, 3, "Foo", "decl", 0, 0, "", -1, False, "", "")


def _js(
    occs: list[Occ],
    *,
    scopes: tuple[Scope, ...] = (_SCOPE,),
    variables: tuple[Variable, ...] = (_VAR,),
) -> dict[str, str]:
    """A module target `Foo` declared by the first occurrence of `src/m.ts`."""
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
    ts_foo = Def("src.m::Foo", "Foo", "const", "src/m.ts", 1, 1, ("t",))
    found = place(_ix(ts_foo), {"src/m.ts": ff})
    assert found is not None
    empty = ModuleSet(frozenset(), frozenset(), frozenset(), frozenset(), ())
    return {
        f"{k[1]}": v
        for k, v in _labels(bind(found, _ix(ts_foo), {"src/m.ts": ff}, {}, empty, "Bar")).items()
    }


def test_javascript_roles() -> None:
    shorthand = replace(_OCC, line=2, role="shorthand")
    commonjs = replace(_OCC, line=3, role="commonjs", var=-1)
    key = replace(_OCC, line=4, role="key", var=-1)
    labels = _js([_OCC, shorthand, commonjs, key])
    assert labels == {"1": "edit", "2": "edit", "3": "commonjs_module"}
    ff = {
        "src/m.ts": FileFacts(
            "src/m.ts",
            "b",
            "typescript",
            (),
            "ok",
            False,
            (_SCOPE,),
            (_VAR,),
            (_OCC, shorthand),
            (),
            (),
        )
    }
    found = place(_ix(Def("src.m::Foo", "Foo", "const", "src/m.ts", 1, 1, ("t",))), ff)
    assert found is not None
    empty = ModuleSet(frozenset(), frozenset(), frozenset(), frozenset(), ())
    assert bind(found, _ix(FOO), ff, {}, empty, "Bar").edits["src/m.ts"][1] == (2, 0, 3, "Foo: Bar")


def test_a_name_both_a_type_and_a_value_declare_or_a_dynamic_scope_keeps_the_file() -> None:
    typed = replace(_VAR, id=1, kinds=("interface",), decls=(1,), type_only=True)
    valued = replace(_VAR, value_only=True)
    rebound = _js([_OCC, replace(_OCC, line=2, var=1)], variables=(valued, typed))
    assert rebound == {"1": "rebound_name"}  # line 2 reads the type, another variable
    inner = Scope(1, "function", 0, 0, 0, 2, "f", -1, "", False, True, ())
    dynamic = _js([_OCC, replace(_OCC, line=2, role="ref", scope=1)], scopes=(_SCOPE, inner))
    assert dynamic == {"1": "file_not_edited", "2": "dynamic_scope"}
