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
from server.code.domain.rename.index_facts import Def, Family, IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import module_set

pytest.importorskip("tree_sitter_python")

FOO = Def("m::Foo", "Foo", "class", "m.py", 1, 1, ("t",))
OWNER = Def("m::Owner", "Owner", "class", "m.py", 1, 5, ("own",))
SUB = Def("m::Sub", "Sub", "class", "m.py", 6, 8, ("sub",))
SAVE = Def("m::Owner::save", "save", "function", "m.py", 2, 3, ("t",))


def _conflicts(
    source: str, new: str, target: Def = FOO, owner: str = "", **kw: object
) -> list[tuple[str, int]]:
    data = source.encode()
    names = tuple(n for n in (target.name, new, owner) if n)
    ff = file_facts("m.py", "b", "python", data, parser_for("python").parse(data), names)
    facts: Mapping[str, FileFacts] = {"m.py": ff}
    ix = IndexFacts((target,), (target,), (), {}, {}, frozenset(), frozenset(), None, ())
    ix = replace(ix, **kw)  # type: ignore[arg-type]
    found = place(ix, facts)
    assert found is not None
    modules = module_set(owner or target.name, {"m.py"}, facts, {})
    sites = bind(found, ix, facts, {}, modules, new)
    return shadowing(sites, facts, ix, found, new)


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
    ],
)
def test_a_module_targets_conflicts(source: str, new: str, lines: list[int]) -> None:
    assert _conflicts(source, new) == [("m.py", n) for n in lines]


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


def test_a_member_targets_conflicts_in_its_class_family() -> None:
    family = Family(OWNER, (SUB,), (), (), (), ())
    defs = (
        Def("m::Sub::store", "store", "function", "m.py", 9, 9, ("s",)),
        Def("x::Apart::store", "store", "function", "x.py", 3, 3, ("x",)),
    )
    found = _conflicts(MEMBERS, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    # the owner's own binding, `self.store` in a subclass, and a subclass's definition
    assert found == [("m.py", 4), ("m.py", 8), ("m.py", 9)]
