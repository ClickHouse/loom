"""Shadowing: the lines where the new name would change what a name means once the edits
apply."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.bind import bind, place
from server.code.domain.rename.conflicts import shadowing
from server.code.domain.rename.facts import FileFacts, file_facts
from server.code.domain.rename.index_facts import Def, EdgeHit, Family, IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import module_set, resolver

pytest.importorskip("tree_sitter_python")

FOO = Def("m::Foo", "Foo", "class", "m.py", 1, 1, ("t",))
OWNER = Def("m::Owner", "Owner", "class", "m.py", 1, 5, ("own",))
SUB = Def("m::Sub", "Sub", "class", "m.py", 6, 8, ("sub",))
SAVE = Def("m::Owner::save", "save", "function", "m.py", 2, 3, ("t",))


def _conflicts(
    source: str,
    new: str,
    target: Def = FOO,
    owner: str = "",
    *,
    others: Mapping[str, str] | None = None,
    **kw: object,
) -> list[tuple[str, int]]:
    """The conflicts of renaming `target`, defined in `m.py`, with `others` beside it.
    A member target's facts are searched for its family classes too."""
    family = kw.get("family")
    subclasses = family.subclasses if isinstance(family, Family) else ()
    names = tuple(n for n in (target.name, new, owner, *(d.name for d in subclasses)) if n)
    facts: dict[str, FileFacts] = {}
    for path, text in {"m.py": source, **(others or {})}.items():
        data = text.encode()
        facts[path] = file_facts(path, "b", "python", data, parser_for("python").parse(data), names)
    ix = IndexFacts((target,), (target,), (), {}, {}, {}, frozenset(), frozenset(), None, ())
    ix = replace(ix, **kw)  # type: ignore[arg-type]
    found = place(ix, facts)
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed)
    modules = module_set(owner or target.name, {"m.py"}, facts, resolve)
    sites = bind(found, ix, facts, facts.keys(), {}, modules, resolve, new)
    return shadowing(sites, facts, ix, found, new, modules, resolve)


@pytest.mark.parametrize(
    ("source", "new", "lines"),
    [
        ("class Foo: pass\nFoo()\n", "Bar", []),
        ("class Foo: pass\nBar = 2\n", "Bar", [2]),  # declared
        ("class Foo: pass\ndef f():\n    Bar = 1\n    return Foo()\n", "Bar", [4]),  # capture
        ("class Foo: pass\ndef f():\n    def Bar(): pass\n", "Bar", []),  # no read meets it
        ("class Foo: pass\nlen([])\n", "len", [2]),  # reverse capture of a builtin
        ("class Foo: pass\ndef f(len):\n    return len\n", "len", []),  # still the param
        (
            "class Foo: pass\nclass C:\n    Bar = 1\n    def f(self):\n        return Foo()\n",
            "Bar",
            [],
        ),
        # a def's type parameter, which its annotations read first
        ("class Foo: pass\ndef f[Bar](x: Foo) -> Bar: ...\n", "Bar", [2]),
    ],
)
def test_a_module_targets_conflicts(source: str, new: str, lines: list[int]) -> None:
    assert _conflicts(source, new) == [("m.py", n) for n in lines]


@pytest.mark.parametrize(
    ("use", "new", "lines"),
    [
        # the alias already names the target; renaming it keeps the alias
        ("from m import Foo as Bar\nBar()\n", "Bar", []),
        # a read a star import supplies meets the file's own binding of the new name,
        # which also competes with the star import for what the file exports
        ("from m import *\nBar = 1\nx = Foo()\n", "Bar", [2, 3]),
        # the star import would supply the new name to a read of a builtin, whether or
        # not the file reads the target
        ("from m import *\nx = Foo()\nlen([])\n", "len", [3]),
        ("from m import *\nlen([])\n", "len", [2]),
        ("from m import *\nx = Foo()\n", "Bar", []),
    ],
)
def test_conflicts_in_a_file_that_imports_the_target(use: str, new: str, lines: list[int]) -> None:
    found = _conflicts(
        "class Foo: pass\n", new, others={"use.py": use}, includes={"use.py": frozenset({"m.py"})}
    )
    assert found == [("use.py", n) for n in lines]


def test_a_barrel_that_binds_the_new_name_beside_a_star_import_of_the_target() -> None:
    # `from pkg import Foo` would become `from pkg import Bar`, which binds other's Bar
    others = {
        "pkg/__init__.py": "from m import *\nfrom other import Bar\n",
        "app/a.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"m.py", "other.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
    }
    found = _conflicts("class Foo: pass\n", "Bar", others=others, includes=includes)
    assert found == [("pkg/__init__.py", 2)]


@pytest.mark.parametrize(
    ("files", "conflict"),
    [
        # a barrel: `from pkg import Foo` would become `from pkg import Bar`, which binds
        # other's Bar, since the later star import wins
        (
            {
                "pkg/__init__.py": "from m import *\nfrom other import *\n",
                "app/a.py": "from pkg import Foo\n",
            },
            ("pkg/__init__.py", 2),
        ),
        # a read a star import supplies, an import of the target and the definition itself,
        # each of which the later star import would rebind
        ({"use.py": "from m import *\nfrom other import *\nx = Foo()\n"}, ("use.py", 2)),
        ({"use.py": "from m import Foo\nfrom other import *\nFoo()\n"}, ("use.py", 2)),
        ({"m.py": "class Foo: pass\nfrom other import *\n"}, ("m.py", 2)),
    ],
)
@pytest.mark.parametrize("other", ["class Bar: pass\n", "class Baz: pass\n"])
def test_another_star_import_that_may_supply_the_new_name_is_a_conflict(
    files: dict[str, str], conflict: tuple[str, int], other: str
) -> None:
    includes = {p: frozenset({"m.py", "other.py"}) for p in files}
    includes["app/a.py"] = frozenset({"pkg/__init__.py"})
    found = _conflicts(
        "class Foo: pass\n", "Bar", others={**files, "other.py": other}, includes=includes
    )
    assert found == ([conflict] if "Bar" in other else [])


FIXTURE = Def("m::db", "db", "fixture", "m.py", 2, 3, ("t",))


@pytest.mark.parametrize(
    ("test", "line", "lines"),
    [
        ("def test_a(db, database):\n    assert db\n", 1, [1]),  # a duplicate parameter
        ("database = 1\ndef test_a(db):\n    return database\n", 2, [3]),  # reverse capture
    ],
)
def test_a_renamed_fixture_parameter_is_checked_in_its_function(
    test: str, line: int, lines: list[int]
) -> None:
    hit = EdgeHit("t", "t", "fixture_use", "treesitter", 1.0)  # at the test's own line
    found = _conflicts(
        "@pytest.fixture\ndef db():\n    return 1\n",
        "database",
        FIXTURE,
        others={"tests/test_a.py": test},
        edges_at={("tests/test_a.py", line): (hit,)},
    )
    assert found == [("tests/test_a.py", n) for n in lines]


def test_conflicts_are_capped() -> None:
    source = "class Foo: pass\n" + "".join(
        f"def f{i}():\n    Bar = 1\n    Foo()\n" for i in range(30)
    )
    assert len(_conflicts(source, "Bar")) == MAX_CONFLICTS


MEMBERS = (
    "class Owner:\n"
    "    def save(self):\n"
    "        return 1\n"
    "    store = None\n"
    "\n"
    "class Sub(Owner):\n"
    "    def go(self):\n"
    "        return self.store\n"
    "    def store(self): pass\n"
    "class Apart:\n"
    "    def go(self):\n"
    "        return self.store\n"
)


@pytest.mark.parametrize("generic", ["", "[T]"])  # a method's type parameters lie between
def test_a_member_targets_conflicts_in_its_class_family(generic: str) -> None:
    family = Family(OWNER, (SUB,), (), (), (), ())
    defs = (
        Def("m::Sub::store", "store", "function", "m.py", 9, 9, ("s",)),
        Def("x::Apart::store", "store", "function", "x.py", 3, 3, ("x",)),
    )
    source = MEMBERS.replace("def go(", f"def go{generic}(")
    found = _conflicts(source, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    # the owner's own binding, `self.store` in a subclass, and a subclass's definition
    assert found == [("m.py", 4), ("m.py", 8), ("m.py", 9)]


def test_a_member_of_the_new_name_on_a_subclasss_other_base_is_a_conflict() -> None:
    # Sub's `store` would be Mixin's, which comes first in its method order
    source = (
        "class Owner:\n"
        "    def save(self):\n"
        "        return 1\n"
        "class Mixin:\n"
        "    def store(self): pass\n"
        "class Sub(Mixin, Owner):\n"
        "    pass\n"
        "class Apart:\n"
        "    def go(self):\n"
        "        self.store = 1\n"
    )
    sub = replace(SUB, start_line=6)
    defs = (Def("m::Mixin::store", "store", "function", "m.py", 5, 5, ("x",)),)
    family = Family(OWNER, (sub,), (), (), (), ())
    found = _conflicts(source, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    assert found == [("m.py", 5)]


LEAF_SOURCE = (
    "class Owner:\n"
    "    def save(self):\n"
    "        return 1\n"
    "class Mid(Owner):\n"
    "    pass\n"
    "class Mixin:\n"
    "    def store(self): pass\n"
    "class Leaf(Mixin, Mid):\n"
    "    pass\n"
)


@pytest.mark.parametrize(
    "subclasses",
    [
        (
            replace(SUB, qualified_name="m::Mid", name="Mid", start_line=4),
            replace(SUB, qualified_name="m::Leaf", name="Leaf", start_line=8),
        ),
        # `class SqlRepo(Mixin, Owner): pass` in a file no plan parses: its bases may be
        # any class
        (replace(SUB, qualified_name="sql::SqlRepo", name="SqlRepo", path="sql.py", start_line=1),),
    ],
)
def test_a_member_of_the_new_name_on_a_mixin_beyond_the_parse_is_a_conflict(
    subclasses: tuple[Def, ...],
) -> None:
    defs = (Def("m::Mixin::store", "store", "function", "m.py", 7, 7, ("x",)),)
    family = Family(OWNER, subclasses, (), (), (), ())
    found = _conflicts(LEAF_SOURCE, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    assert found == [("m.py", 7)]
