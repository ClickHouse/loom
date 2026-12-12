"""Pass A over Python: each occurrence of a searched name gets its role, the scope its
lookup starts in and the variable it resolves to, by Python's own scoping rules."""

from __future__ import annotations

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.facts import FileFacts, failed_facts, file_facts

pytest.importorskip("tree_sitter_python")


def _facts(source: str, *names: str, path: str = "pkg/m.py") -> FileFacts:
    data = source.encode()
    return file_facts(path, "blob", "python", data, parser_for("python").parse(data), names)


def _where(ff: FileFacts, var: int) -> str:
    """The scope a variable binds in, as `kind:owner`; `free` for no variable."""
    if var < 0:
        return "free"
    scope = ff.scopes[ff.variables[var].scope]
    return f"{scope.kind}:{scope.owner}"


def _occs(source: str, name: str = "Foo") -> list[tuple[int, int, str, str]]:
    """(line, col, role, where its variable binds) of every occurrence of `name`."""
    ff = _facts(source, name, "Bar")
    return [(o.line, o.col, o.role, _where(ff, o.var)) for o in ff.occs if o.name == name]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # a def's name, decorators, defaults, annotations and a class's bases are read
        # outside the scope the def or class opens; its parameters bind inside
        (
            "@Foo\ndef f(Foo, a: Foo = Foo) -> Foo:\n    return Foo\n",
            [
                (1, 1, "ref", "free"),
                (2, 6, "decl", "function:f"),
                (2, 14, "ref", "free"),
                (2, 20, "ref", "free"),
                (2, 28, "ref", "free"),
                (3, 11, "ref", "function:f"),
            ],
        ),
        (
            "class Foo(Foo):\n    def Foo(self):\n        return Foo\n",
            [
                (1, 6, "decl", "module:"),
                (1, 10, "ref", "module:"),  # the bases read the module's name
                (2, 8, "decl", "class:Foo"),
                (3, 15, "ref", "module:"),  # methods skip the class scope
            ],
        ),
        # a comprehension binds its targets; its first iterable is read outside it
        (
            "Foo = 1\ndef f():\n    return [Foo for Foo in Foo]\n",
            [
                (1, 0, "decl", "module:"),
                (3, 12, "ref", "comprehension:"),
                (3, 20, "decl", "comprehension:"),
                (3, 27, "ref", "module:"),
            ],
        ),
        # a walrus in a comprehension binds in the function around it
        (
            "def f(xs):\n    [y for y in xs if (Foo := y)]\n    return Foo\n",
            [(2, 23, "decl", "function:f"), (3, 11, "ref", "function:f")],
        ),
        # `global` and `nonlocal` move a binding out of the function
        (
            "def f():\n    global Foo\n    Foo = 1\n",
            [(2, 11, "ref", "module:"), (3, 4, "decl", "module:")],
        ),
        (
            "def f():\n    Foo = 0\n    def g():\n        nonlocal Foo\n        Foo += 1\n",
            [
                (2, 4, "decl", "function:f"),
                (4, 17, "ref", "function:f"),
                (5, 8, "decl", "function:f"),
            ],
        ),
        # any binding in a function makes the name local to all of it
        (
            "Foo = 1\ndef f():\n    print(Foo)\n    Foo = 2\n",
            [
                (1, 0, "decl", "module:"),
                (3, 10, "ref", "function:f"),
                (4, 4, "decl", "function:f"),
            ],
        ),
        # a class body reads by position: before its own binding, the module's
        (
            "from m import Foo\nclass C:\n    x = Foo()\n    Foo = 1\n    y = Foo\n",
            [
                (1, 14, "decl", "module:"),
                (3, 8, "ref", "module:"),
                (4, 4, "decl", "class:C"),
                (5, 8, "ref", "class:C"),
            ],
        ),
        # a module body reads by position too; a function reads any module binding
        (
            "print(Foo)\ndef f():\n    return Foo\nFoo = 1\n",
            [
                (1, 6, "ref", "free"),
                (3, 11, "ref", "module:"),
                (4, 0, "decl", "module:"),
            ],
        ),
        # bindings of every other statement
        (
            "for Foo in x: pass\nwith a as Foo: pass\ntry:\n    pass\n"
            "except E as Foo:\n    pass\ndel Foo\n",
            [
                (1, 4, "decl", "module:"),
                (2, 10, "decl", "module:"),
                (5, 12, "decl", "module:"),
                (7, 4, "decl", "module:"),
            ],
        ),
        (
            "match v:\n    case [Foo, *rest]: pass\n    case P(Foo=x): pass\n"
            "    case Color.Foo: pass\n",
            [
                (2, 10, "decl", "module:"),
                (3, 11, "kwarg", "free"),
                (4, 15, "member", "free"),
            ],
        ),
    ],
)
def test_each_occurrence_has_its_role_and_scope(
    source: str, expected: list[tuple[int, int, str, str]]
) -> None:
    assert _occs(source) == expected


def test_imports_bind_their_local_names_with_their_modules() -> None:
    ff = _facts(
        "import Foo.b\nimport a.Foo as c\nfrom .m import Foo as y, z\nfrom m import Foo\n",
        "Foo",
        "y",
        "c",
    )
    rows = [(o.line, o.role, o.spec) for o in ff.occs if o.name == "Foo"]
    assert rows == [
        (1, "decl", ""),
        (2, "import_spec", ""),
        (3, "import_spec", ".m"),
        (4, "decl", ""),
    ]
    imports = {v.name: (v.kinds, v.module_spec, v.imported) for v in ff.variables}
    assert imports == {
        "Foo": (("import", "from_import"), "Foo.b", "Foo"),
        "c": (("import_alias",), "a.Foo", ""),
        "y": (("import_alias",), ".m", "Foo"),
    }


def test_strings_name_the_name_by_where_they_stand() -> None:
    ff = _facts(
        '__all__ = ["Foo"]\n'
        'patch("pkg.models.Foo")\n'
        'def f(x: "Foo", y: "list[Foo]"): pass\n'
        'getattr(o, "Foo"); globals()["Foo"]\n'
        '@pytest.mark.usefixtures("Foo")\ndef test(): pass\n'
        's = f"{Foo} and Foo"  # Foo\n',
        "Foo",
    )
    rows = [(o.line, o.role, o.call_name, o.spec) for o in ff.occs]
    assert rows == [
        (1, "all_entry", "", ""),
        (2, "string_dotted", "patch", "pkg.models"),
        (3, "string_annotation", "", "Foo"),
        (3, "string_annotation", "", "list[Foo]"),
        (4, "string_exact", "getattr", ""),
        (4, "string_exact", "globals", ""),
        (5, "fixture_mark", "pytest.mark.usefixtures", ""),
        (7, "ref", "", ""),  # an f-string's interpolation is code
        (7, "string", "", ""),
        (7, "comment", "", ""),
    ]


def test_a_non_ascii_neighbour_drops_a_match_only_when_it_continues_the_name() -> None:
    ff = _facts("Fooé = 1\nFoo = 2  # Foo’s value, “Foo”\n", "Foo")
    assert [(o.line, o.col, o.role) for o in ff.occs] == [
        (2, 0, "decl"),
        (2, 11, "comment"),
        (2, 29, "comment"),
    ]


def test_members_record_their_receiver_and_its_root_binding() -> None:
    ff = _facts(
        "import pkg.models as pm\nx = Owner()\ndef f(y: Optional[Owner]):\n"
        "    pm.Foo(); x.Foo; y.Foo; self.Foo; C().Foo\n",
        "Foo",
    )
    roots = {v.name: v for v in ff.variables}
    assert roots["x"].value_type == "Owner" and roots["y"].value_type == "Owner"
    rows = [(o.receiver, o.receiver_var, o.call) for o in ff.occs if o.role == "member"]
    assert rows == [
        ("pm", roots["pm"].id, True),
        ("x", roots["x"].id, False),
        ("y", roots["y"].id, False),
        ("self", -1, False),
        ("C()", -1, False),  # `C` is bound nowhere
    ]


def test_methods_record_their_receiver_unless_static() -> None:
    ff = _facts(
        "class C(Base, metaclass=M):\n    def a(self): pass\n    @classmethod\n"
        "    def b(cls): pass\n    @staticmethod\n    def c(x): pass\n",
        "self",
        "cls",
        "x",
    )
    methods = {s.owner: s.receiver for s in ff.scopes if s.kind == "function"}
    assert methods == {"a": "self", "b": "cls", "c": ""}
    assert next(s.bases for s in ff.scopes if s.owner == "C") == ("Base",)


def test_star_specs_fixture_names_and_line_text() -> None:
    long = "x" * 200
    ff = _facts(
        "from .models import *\nif TYPE_CHECKING:\n    from typing import *\n"
        f'@pytest.fixture(name="client")\ndef Foo(): pass\nFoo  # {long}\n',
        "Foo",
    )
    assert ff.star_specs == (".models", "typing")
    assert ff.variables[0].fixture_name == "client"
    assert ff.line_text[0] == (5, "def Foo(): pass")
    assert ff.line_text[1][1].endswith("…") and len(ff.line_text[1][1].encode()) <= 163
    assert not ff.has_error and ff.status == "ok"


def test_a_file_that_could_not_be_read_has_its_status_and_nothing_else() -> None:
    ff = failed_facts("a.py", "blob", "python", ("Foo",), "parse_failed")
    assert (ff.status, ff.occs, ff.variables, ff.weight()) == ("parse_failed", (), (), 512)
