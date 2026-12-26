"""Every field a pinned op's handler names in `ignored_args` is a decision.

A field of an op with a contract that a server of this release names in `ignored_args` is
either in the op's explicit `APPLIED_FIELDS` row, checked because the caller's own request
shows why it was named and the caller can leave it out (`knowledge.get`'s `links` at a past
time), or in `UNCHECKED_CONTRACT_FIELDS` with the reason the caller cannot see
(`knowledge.catalog`'s `lint`, named for the caller's role).

The census reads the module of each pinned op's handler and every `server.` module that
module imports, one level deep: a write in a module only those modules import is not seen.
A write counts against every pinned op whose handler module is, or imports, the module
that holds it. The census finds every place that writes `ignored_args` (an assignment, a
keyword argument, a dict key, an item added) and reads string literals, None, and lists,
tuples, sets, conditionals, `or` and `+` of them. A name is read when the writing function
binds it by assignment, together with what the function adds to it, or when the module
binds it by assignment and no function around the write binds it. A read of
`ignored_args` itself adds nothing, since what it holds came from another write, and a
model field declared with `Field(default_factory=list)` writes nothing. Any other write is
named unless `UNREAD` lists its function with why: a name bound in a function around the
write, a parameter, a loop variable, a list handed to a call or a method taken as a value.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from scripts.codegen.common import contract_fields
from server.operations.applied_fields import APPLIED_FIELDS, UNCHECKED_CONTRACT_FIELDS
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS

FIELD = "ignored_args"
ROOT = Path(__file__).resolve().parents[2]

# The functions, as `module:qualname`, that write `ignored_args` in a form the census does
# not read, each with the fields it names and why neither table needs them.
UNREAD: dict[str, str] = {}

# The list methods that add to `ignored_args`, those that only remove or read, and the
# builtins that read a list without changing it.
_ADDS = frozenset({"append", "extend", "insert", "add", "update"})
_KEEPS = frozenset({"remove", "discard", "pop", "clear", "sort", "reverse", "copy", "count"})
_COPIES = frozenset({"bool", "frozenset", "len", "list", "set", "sorted", "tuple"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_BINDS = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)


class _Unread(Exception):
    """A write of `ignored_args` in a form the census does not read."""


class _Census:
    """The places one module writes `ignored_args`, with the strings each can write."""

    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)
        self.parent = {
            child: node for node in ast.walk(self.tree) for child in ast.iter_child_nodes(node)
        }

    def sites(self) -> Iterator[tuple[str, int, frozenset[str] | None]]:
        """(qualname of the function, line, strings) per write, strings None when the
        census cannot read it."""
        for node in ast.walk(self.tree):
            if not _names_field(node):
                continue
            scope = self._scope(node)
            try:
                written = self._written(node)
                if written is None:
                    continue
                strings = frozenset().union(*(self._strings(e, scope, set()) for e in written))
            except _Unread:
                strings = None
            yield self._qualname(node), getattr(node, "lineno", 0), strings

    def _written(self, node: ast.AST) -> list[ast.expr] | None:
        """What `node`, a mention of the field, writes into it; None for a read."""
        parent = self.parent[node]
        if isinstance(node, ast.keyword):
            return [node.value]
        if isinstance(node, ast.Constant):
            if isinstance(parent, ast.Dict) and any(key is node for key in parent.keys):
                return [parent.values[[key is node for key in parent.keys].index(True)]]
            if isinstance(parent, (ast.Tuple, ast.List, ast.Set)):
                return None  # a field name among others
            if isinstance(parent, ast.Call) and _method(parent) == "get":
                return None
            if not (isinstance(parent, ast.Subscript) and parent.slice is node):
                raise _Unread
            node, parent = parent, self.parent[parent]
        assert isinstance(node, (ast.Attribute, ast.Name, ast.Subscript))
        if isinstance(node.ctx, ast.Store):
            if isinstance(parent, ast.AnnAssign) and parent.value is None:
                return None
            if isinstance(parent, _BINDS) and parent.value is not None:
                return [parent.value]
            raise _Unread
        if isinstance(node.ctx, ast.Del):
            return None
        return self._added(node)

    def _added(self, node: ast.expr) -> list[ast.expr] | None:
        """What a read of a list adds to it (None for nothing), raising _Unread when the
        read hands the list on anywhere but `ignored_args`, where the census reads it."""
        parent = self.parent[node]
        if isinstance(parent, ast.Attribute):
            call = self.parent.get(parent)
            if not (isinstance(call, ast.Call) and call.func is parent):
                raise _Unread
            if parent.attr in _KEEPS:
                return None
            if parent.attr not in _ADDS or call.keywords:
                raise _Unread
            return call.args[1:] if parent.attr == "insert" else call.args
        if isinstance(parent, ast.Call) and any(arg is node for arg in parent.args):
            if isinstance(parent.func, ast.Name) and parent.func.id in _COPIES:
                return None
            raise _Unread
        if isinstance(parent, ast.keyword):
            if parent.arg == FIELD:
                return None
            raise _Unread
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            if parent.value is not node:
                return None
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            if all(_names_field(t) for t in targets):
                return None
            raise _Unread
        if isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Store):
            raise _Unread
        return None

    def _strings(self, expr: ast.expr, scope: ast.AST, seen: set[str]) -> frozenset[str]:
        """Every string `expr`, written in `scope`, can put in a list of names."""
        match expr:
            case ast.Constant(value=None):
                return frozenset()
            case ast.Constant(value=str(value)):
                return frozenset({value})
            case ast.List(elts) | ast.Tuple(elts) | ast.Set(elts) | ast.BoolOp(values=elts):
                return frozenset().union(*(self._strings(e, scope, seen) for e in elts))
            case ast.Starred(value) | ast.NamedExpr(value=value):
                return self._strings(value, scope, seen)
            case ast.IfExp(body=left, orelse=right) | ast.BinOp(left, ast.Add(), right):
                return self._strings(left, scope, seen) | self._strings(right, scope, seen)
            case ast.Call(func=ast.Name(id), args=[arg]) if id in _COPIES:
                return self._strings(arg, scope, seen)
            case ast.Call(
                func=ast.Name("Field" | "field"),
                args=[],
                keywords=[ast.keyword("default_factory", ast.Name("list"))],
            ):
                return frozenset()
            case ast.Attribute(attr=attr) if attr == FIELD:
                return frozenset()  # what other writes put there
            case ast.Name(id):
                if id in seen:
                    return frozenset()
                owner, values = self._values(id, scope)
                return frozenset().union(*(self._strings(v, owner, {*seen, id}) for v in values))
        raise _Unread

    def _values(self, name: str, scope: ast.AST) -> tuple[ast.AST, list[ast.expr]]:
        """The scope that binds `name` for a read in `scope`, which is `scope` itself or the
        module, with the values it assigns and what its code adds. A parameter of `scope`
        or of a function around it, a name a function around it binds, and a binding other
        than an assignment raise _Unread."""
        owner = scope
        while True:
            if isinstance(owner, _SCOPES) and name in _parameters(owner):
                raise _Unread
            stores = [
                node
                for node in _own(owner)
                if isinstance(node, ast.Name)
                and node.id == name
                and isinstance(node.ctx, ast.Store)
            ]
            if stores and owner is not scope and owner is not self.tree:
                raise _Unread
            if stores or owner is self.tree:
                break
            owner = self._scope(owner)
        if not stores or any(
            isinstance(node, ast.Global) and name in node.names for node in ast.walk(self.tree)
        ):
            raise _Unread
        values: list[ast.expr] = []
        for store in stores:
            holder = self.parent[store]
            if not isinstance(holder, _BINDS):
                raise _Unread
            if holder.value is not None:
                values.append(holder.value)
        for node in ast.walk(owner):
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
                values += self._added(node) or []
        return owner, values

    def _scope(self, node: ast.AST) -> ast.AST:
        """The innermost function around `node`, or the module."""
        node = self.parent[node]
        while not isinstance(node, (*_SCOPES, ast.Module)):
            node = self.parent[node]
        return node

    def _qualname(self, node: ast.AST) -> str:
        names: list[str] = []
        while node is not self.tree:
            node = self.parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.insert(0, node.name)
        return ".".join(names) or "<module>"


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of `scope` outside the functions and classes it defines."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (*_SCOPES, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _names_field(node: ast.AST) -> bool:
    match node:
        case ast.Attribute(attr=name) | ast.Name(id=name) | ast.keyword(arg=name):
            return name == FIELD
        case ast.Constant(value=value):
            return value == FIELD
    return False


def _method(call: ast.Call) -> str | None:
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _parameters(scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> set[str]:
    a = scope.args
    rest = [arg for arg in (a.vararg, a.kwarg) if arg is not None]
    return {arg.arg for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs, *rest)}


def _source(module: str) -> Path | None:
    for path in (f"{module.replace('.', '/')}.py", f"{module.replace('.', '/')}/__init__.py"):
        if (ROOT / path).is_file():
            return ROOT / path
    return None


def _imports(module: str) -> set[str]:
    """The `server.` modules `module` imports, a package's `__init__` included."""
    path = _source(module)
    assert path, module
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module, f"{module}: a relative import"
            found |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    return {name for name in found if name.startswith("server.") and _source(name)}


def _scanned() -> dict[str, list[Operation]]:
    """Each module the census reads, with the pinned ops whose writes it may hold."""
    modules: dict[str, list[Operation]] = {}
    for op in ALL_OPERATIONS:
        if op.contract:
            handler = op.handler.__module__
            assert re.fullmatch(r"server\.\w+\.app(\.\w+)+", handler), (op.name, handler)
            for module in {handler, *_imports(handler)}:
                modules.setdefault(module, []).append(op)
    return modules


def _census(module: str) -> _Census:
    path = _source(module)
    assert path, module
    return _Census(path.read_text(encoding="utf-8"))


def _problems(unchecked: Mapping[str, Mapping[str, str]]) -> list[str]:
    problems: list[str] = []
    unread: set[str] = set()
    for module, ops in sorted(_scanned().items()):
        for function, line, strings in _census(module).sites():
            where = f"{module}:{function}"
            if strings is None:
                unread.add(where)
                if where not in UNREAD:
                    problems.append(
                        f"{where} (line {line}) writes {FIELD} in a form the census does "
                        "not read: write it as literals, or list the function in UNREAD "
                        "with the fields it names and why"
                    )
                continue
            for op in ops:
                for field in sorted(strings & set(contract_fields(op))):
                    if field in APPLIED_FIELDS.get(op.name, {}):
                        continue
                    if field in unchecked.get(op.name, {}):
                        continue
                    problems.append(
                        f"{op.name} {field}: {where} (line {line}) names it in {FIELD}; "
                        "add it to the op's APPLIED_FIELDS row if the request shows why "
                        "it is named, else to UNCHECKED_CONTRACT_FIELDS with the reason"
                    )
    problems += [
        f"UNREAD lists {where}, which writes no {FIELD} the census cannot read"
        for where in UNREAD.keys() - unread
    ]
    return problems


def test_every_field_a_pinned_handler_names_is_in_its_row_or_unchecked() -> None:
    assert _problems(UNCHECKED_CONTRACT_FIELDS) == []


def test_the_census_reads_the_fields_the_handlers_name() -> None:
    """The census finds what the handlers write: `lint` for the caller's role, and `links`
    and `explain` at a past time or for a catalogue card; and it reaches a module a handler
    imports, where `knowledge.get` names `links.derived` for a read that walks no derived
    link."""
    read = {
        module: set().union(*(s for _, _, s in _census(module).sites() if s is not None))
        for module in _scanned()
    }
    assert read["server.knowledge.app.catalog"] == {"lint"}
    assert read["server.knowledge.app.document_reads"] == {"links", "explain"}
    assert read["server.knowledge.app.item_links_read"] == {"links.derived"}


def test_a_field_named_for_the_callers_role_must_be_unchecked() -> None:
    unchecked = {**UNCHECKED_CONTRACT_FIELDS, "knowledge.catalog": {}}
    problems = _problems(unchecked)
    assert len(problems) == 1
    assert problems[0].startswith("knowledge.catalog lint: server.knowledge.app.catalog:")


def test_a_field_name_among_others_is_no_write() -> None:
    source = (
        'KEEP = frozenset({"graph", "ignored_args"})\n'
        'def f(d):\n    return omit(d, ("ignored_args",))'
    )
    assert list(_Census(source).sites()) == []


@pytest.mark.parametrize(
    ("source", "strings"),
    [
        ('def f(out, x):\n    out.ignored_args = ["a"] if x else None', {"a"}),
        ('def f(out):\n    out.ignored_args += ("a",)', {"a"}),
        ('def f(out):\n    out.ignored_args.append("a")', {"a"}),
        ('NAMES = ("b",)\ndef f():\n    return {"ignored_args": ["a", *NAMES]}', {"a", "b"}),
        (
            'def f(x):\n    names = []\n    if x:\n        names.append("a")\n'
            "    return Out(ignored_args=names or None)",
            {"a"},
        ),
        ("def f(names):\n    return Out(ignored_args=names)", None),
        ("def f(out, name):\n    out.ignored_args.append(name)", None),
        ('def f(out):\n    names = ["a"]\n    fill(names)\n    out.ignored_args = names', None),
        ('def f(out):\n    names = out.ignored_args\n    names.append("a")', None),
        ('def f(out):\n    setattr(out, "ignored_args", ["a"])', None),
        ('def f(out, x):\n    out.ignored_args = [f"{x}"]', None),
        ('def f(out):\n    out.ignored_args = [*(out.ignored_args or []), "a.b"]', {"a.b"}),
        ("class Out:\n    ignored_args: list[str] = Field(default_factory=list)", set()),
        ('def f(d):\n    d.setdefault("ignored_args", []).append("a")', None),
        ('def f(out, x):\n    out.ignored_args = [n for n in ("a", "b") if n != x]', None),
        # A list an enclosing function builds, written in a nested function or a lambda.
        (
            'def f(out):\n    names = []\n    names.append("a")\n'
            "    def g():\n        out.ignored_args = names\n    g()",
            None,
        ),
        (
            'def f():\n    names = []\n    names.append("a")\n'
            "    return lambda: Out(ignored_args=names)",
            None,
        ),
        # A parameter of an enclosing function, beside a module name it shadows.
        (
            "names = ()\ndef f(out, names):\n"
            "    def g():\n        out.ignored_args = names\n    g()",
            None,
        ),
        # A list method taken as a value.
        (
            'def f(out):\n    names = []\n    add = names.append\n    add("a")\n'
            "    out.ignored_args = names",
            None,
        ),
    ],
)
def test_the_census_reads_literal_forms_and_names_any_other(
    source: str, strings: set[str] | None
) -> None:
    sites = [s for _, _, s in _Census(source).sites()]
    assert sites == [None if strings is None else frozenset(strings)]
