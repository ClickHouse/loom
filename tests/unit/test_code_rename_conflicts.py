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
    decls = found.owner_decls if owner else found.decls
    modules = module_set(owner or target.name, decls, facts, resolve)
    sites = bind(found, ix, facts, facts.keys(), {}, modules, resolve, new)
    return shadowing(sites, facts, ix, found, new, modules)


@pytest.mark.parametrize(
    ("source", "new", "lines"),
    [
        ("class Foo: pass\nFoo()\n", "Bar", []),
        ("class Foo: pass\nBar = 2\n", "Bar", [2]),  # declared
        ("class Foo: pass\ndef f():\n    Bar = 1\n    return Foo()\n", "Bar", [4]),  # capture
        ("class Foo: pass\ndef f():\n    def Bar(): pass\n", "Bar", []),  # no read meets it
        ("class Foo: pass\nlen([])\n", "len", [2]),  # reverse capture of a builtin
        ("class Foo: pass\ndef f(len):\n    return len\n", "len", []),  # still the param
        # a class's `len` that may not be bound: then the read would find the target
        ("class Foo: pass\nclass C:\n    if a:\n        len = 1\n    x = len\n", "len", [5]),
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
        # the file's own binding of the new name competes with the star import for what
        # the file exports
        ("from m import *\nBar = 1\nx = Foo()\n", "Bar", [2]),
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


CONFTEST_DB = Def("tests.conftest::db", "db", "fixture", "tests/conftest.py", 2, 3, ("t",))


@pytest.mark.parametrize(
    "database",
    [
        # pytest gives the tests below tests/sub/ that request `user` this `database`
        # once `user(db)` is renamed: the conftest's request follows the test's location
        "tests/sub/conftest.py",
        "conftest.py",
        "tests/other/conftest.py",
        "tests/test_b.py",
        "app/plugin.py",
    ],
)
def test_every_fixture_of_the_new_name_is_a_conflict(database: str) -> None:
    hit = EdgeHit("t", "t", "fixture_use", "treesitter", 1.0)
    others = {
        "tests/conftest.py": "@pytest.fixture\ndef db():\n    return 1\n"
        "@pytest.fixture\ndef user(db):\n    return db.user()\n",
        "tests/sub/test_x.py": "def test_x(user):\n    assert user\n",
    }
    defs = (Def("x::database", "database", "fixture", database, 2, 3, ("d",)),)
    found = _conflicts(
        "",
        "database",
        CONFTEST_DB,
        others=others,
        edges_at={("tests/conftest.py", 5): (hit,)},
        new_name_defs=defs,
    )
    assert found == [(database, 2)]


@pytest.mark.parametrize(
    ("database", "line"),
    [
        # the index names it `make_db`, while pytest serves it as `database`
        ('@pytest.fixture(name="database")\ndef make_db():\n    return 2\n', 1),
        # the index reads `pytest.fixture` alone, and records this one as a function
        ("@pytest_asyncio.fixture\nasync def database():\n    return 2\n", 2),
    ],
)
def test_a_fixture_of_the_new_name_the_index_names_otherwise_is_a_conflict(
    database: str, line: int
) -> None:
    hit = EdgeHit("t", "t", "fixture_use", "treesitter", 1.0)
    others = {
        "tests/conftest.py": "@pytest.fixture\ndef db():\n    return 1\n"
        "@pytest.fixture\ndef user(db):\n    return db.user()\n",
        "tests/sub/conftest.py": database,
    }
    found = _conflicts(
        "", "database", CONFTEST_DB, others=others, edges_at={("tests/conftest.py", 5): (hit,)}
    )
    assert found == [("tests/sub/conftest.py", line)]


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
    family = Family(OWNER, (SUB,), (), (), (), (), True)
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
    family = Family(OWNER, (sub,), (), (), (), (), True)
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


MID = replace(SUB, qualified_name="m::Mid", name="Mid", start_line=4)


@pytest.mark.parametrize(
    ("subclasses", "complete"),
    [
        ((MID, replace(SUB, qualified_name="m::Leaf", name="Leaf", start_line=8)), True),
        # `class SqlRepo(Mixin, Owner): pass` in a file no plan parses: its bases may be
        # any class
        (
            (
                replace(
                    SUB, qualified_name="sql::SqlRepo", name="SqlRepo", path="sql.py", start_line=1
                ),
            ),
            True,
        ),
        # a family read that stopped before Leaf: a subclass past it may have any base
        ((MID,), False),
    ],
)
def test_a_member_of_the_new_name_on_a_mixin_beyond_the_parse_is_a_conflict(
    subclasses: tuple[Def, ...], complete: bool
) -> None:
    defs = (Def("m::Mixin::store", "store", "function", "m.py", 7, 7, ("x",)),)
    family = Family(OWNER, subclasses, (), (), (), (), complete)
    found = _conflicts(LEAF_SOURCE, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    assert found == [("m.py", 7)]


def test_a_member_of_the_new_name_on_a_base_named_like_a_family_class_is_a_conflict() -> None:
    # User's `store` would be ext.orm's `Model.store`, which comes first in its method order
    source = "class Owner:\n    def save(self):\n        return 1\nclass Model(Owner):\n    pass\n"
    user = (
        "from ext.orm import models\nfrom m import Owner\n"
        "class User(models.Model, Owner):\n    pass\n"
    )
    subclasses = (
        replace(SUB, qualified_name="m::Model", name="Model", start_line=4),
        replace(SUB, qualified_name="user::User", name="User", path="user.py", start_line=3),
    )
    defs = (
        Def("ext.orm.models::Model::store", "store", "function", "ext/orm/models.py", 2, 2, ("x",)),
    )
    found = _conflicts(
        source,
        "store",
        SAVE,
        "Owner",
        others={"user.py": user},
        family=Family(OWNER, subclasses, (), (), (), (), True),
        new_name_defs=defs,
        includes={"user.py": frozenset({"m.py"})},
    )
    assert found == [("ext/orm/models.py", 2)]
