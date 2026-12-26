"""Every field a pinned op's handler names in `ignored_args` is a decision.

A field of an op with a contract that a server of this release names in `ignored_args` is
either in the op's explicit `APPLIED_FIELDS` row, checked because the caller's own request
shows why it was named and the caller can leave it out (`knowledge.get`'s `links` at a past
time), or in `UNCHECKED_CONTRACT_FIELDS` with the reason the caller cannot see
(`knowledge.catalog`'s `lint`, named for the caller's role). The census scans the module of
each pinned op's handler for every place that writes `ignored_args`: an assignment, a
keyword argument, a dict key, an item added. It reads string literals, None, collections,
comprehensions, conditionals and concatenations of them, and names the same function or the
module binds to those or loops over literal tuples of. A place it cannot read is named
unless `UNREAD` lists its function with why.
"""

from __future__ import annotations

import ast
import inspect
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from scripts.codegen.common import contract_fields
from server.operations.applied_fields import APPLIED_FIELDS, UNCHECKED_CONTRACT_FIELDS
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS

FIELD = "ignored_args"

# The functions, as `module:qualname`, that write `ignored_args` in a form the census does
# not read, each with the fields it names and why neither table needs them.
UNREAD: dict[str, str] = {}

# The list methods that add to `ignored_args`, those that only remove or read, and the
# builtins that read a list without changing it.
_ADDS = frozenset({"append", "extend", "insert", "add", "update"})
_KEEPS = frozenset({"remove", "discard", "pop", "clear", "sort", "reverse", "copy", "count"})
_COPIES = frozenset({"bool", "frozenset", "len", "list", "set", "sorted", "tuple"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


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
            if isinstance(parent, ast.Call) and _method(parent) == "get":
                return None
            if not (isinstance(parent, ast.Subscript) and parent.slice is node):
                raise _Unread
            node, parent = parent, self.parent[parent]
        assert isinstance(node, (ast.Attribute, ast.Name, ast.Subscript))
        if isinstance(node.ctx, ast.Store):
            if isinstance(parent, ast.AnnAssign) and parent.value is None:
                return None
            if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                return [parent.value] if parent.value is not None else None
            raise _Unread
        if isinstance(node.ctx, ast.Del):
            return None
        return self._added(node)

    def _added(self, node: ast.expr) -> list[ast.expr] | None:
        """What a read of a list adds to it (None for nothing), raising _Unread when the
        read hands the list on anywhere but `ignored_args`, where the census reads it."""
        parent = self.parent[node]
        call = self.parent.get(parent)
        if isinstance(parent, ast.Attribute) and isinstance(call, ast.Call):
            if call.func is not parent or parent.attr in _KEEPS:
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
        """Every string `expr` can put in a list of names."""
        match expr:
            case ast.Constant(value=None):
                return frozenset()
            case ast.Constant(value=str(value)):
                return frozenset({value})
            case ast.List(elts) | ast.Tuple(elts) | ast.Set(elts) | ast.BoolOp(values=elts):
                return frozenset().union(*(self._strings(e, scope, seen) for e in elts))
            case ast.Starred(value) | ast.NamedExpr(value=value):
                return self._strings(value, scope, seen)
            case ast.ListComp(elt) | ast.SetComp(elt) | ast.GeneratorExp(elt):
                return self._strings(elt, scope, seen)
            case ast.IfExp(body=left, orelse=right) | ast.BinOp(left, ast.Add(), right):
                return self._strings(left, scope, seen) | self._strings(right, scope, seen)
            case ast.Call(func=ast.Name(id), args=[arg]) if id in _COPIES:
                return self._strings(arg, scope, seen)
            case ast.Name(id):
                if id in seen:
                    return frozenset()
                values = [*self._values(id, scope, seen), *self._adds(id, scope)]
                return frozenset().union(*(self._strings(v, scope, {*seen, id}) for v in values))
        raise _Unread

    def _values(self, name: str, scope: ast.AST, seen: set[str]) -> list[ast.expr]:
        """The expressions `name` is bound to in `scope`, or in the module when `scope`
        binds it nowhere. A parameter, or a binding other than an assignment or a loop over
        a literal collection, raises _Unread."""
        if isinstance(scope, _SCOPES) and name in {a.arg for a in _parameters(scope)}:
            raise _Unread
        stores = [
            node
            for node in ast.walk(scope)
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
        ]
        if not stores:
            if scope is self.tree:
                raise _Unread
            return self._values(name, self.tree, seen)
        values: list[ast.expr] = []
        for target in stores:
            path: list[int] = []
            node: ast.AST = target
            while isinstance(holder := self.parent[node], (ast.Tuple, ast.List)):
                path.insert(0, [e is node for e in holder.elts].index(True))
                node = holder
            if isinstance(holder, (ast.For, ast.comprehension)) and holder.target is node:
                bound = self._items(holder.iter, scope, seen)
            elif isinstance(holder, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                if holder.value is None:
                    continue
                bound = [holder.value]
            else:
                raise _Unread
            for index in path:
                bound = [_item(value, index) for value in bound]
            values += bound
        return values

    def _items(self, expr: ast.expr, scope: ast.AST, seen: set[str]) -> list[ast.expr]:
        """The elements of `expr`, a literal collection or a name bound only to some."""
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)) and not any(
            isinstance(e, ast.Starred) for e in expr.elts
        ):
            return list(expr.elts)
        if isinstance(expr, ast.Name) and expr.id not in seen and not self._adds(expr.id, scope):
            values = self._values(expr.id, scope, {*seen, expr.id})
            return [item for value in values for item in self._items(value, scope, seen)]
        raise _Unread

    def _adds(self, name: str, scope: ast.AST) -> list[ast.expr]:
        """What the reads of `name` in `scope` add to it."""
        added: list[ast.expr] = []
        for node in ast.walk(scope):
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
                added += self._added(node) or []
        return added

    def _scope(self, node: ast.AST) -> ast.AST:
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


def _names_field(node: ast.AST) -> bool:
    match node:
        case ast.Attribute(attr=name) | ast.Name(id=name) | ast.keyword(arg=name):
            return name == FIELD
        case ast.Constant(value=value):
            return value == FIELD
    return False


def _method(call: ast.Call) -> str | None:
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _parameters(scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[ast.arg]:
    a = scope.args
    rest = [arg for arg in (a.vararg, a.kwarg) if arg is not None]
    return [*a.posonlyargs, *a.args, *a.kwonlyargs, *rest]


def _item(expr: ast.expr, index: int) -> ast.expr:
    if isinstance(expr, (ast.Tuple, ast.List)) and index < len(expr.elts):
        element = expr.elts[index]
        if not any(isinstance(e, ast.Starred) for e in expr.elts[: index + 1]):
            return element
    raise _Unread


def _handler_modules() -> dict[str, list[Operation]]:
    modules: dict[str, list[Operation]] = {}
    for op in ALL_OPERATIONS:
        if op.contract:
            modules.setdefault(op.handler.__module__, []).append(op)
    return modules


def _census(module: str) -> _Census:
    source = inspect.getsourcefile(sys.modules[module])
    assert source, module
    return _Census(Path(source).read_text(encoding="utf-8"))


def _problems(unchecked: Mapping[str, Mapping[str, str]]) -> list[str]:
    problems: list[str] = []
    unread: set[str] = set()
    for module, ops in sorted(_handler_modules().items()):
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
        f"UNREAD lists {where}, which the census reads" for where in UNREAD.keys() - unread
    ]
    return problems


def test_every_field_a_pinned_handler_names_is_in_its_row_or_unchecked() -> None:
    assert _problems(UNCHECKED_CONTRACT_FIELDS) == []


def test_the_census_reads_the_fields_the_handlers_name() -> None:
    """The census finds what the handlers write: `lint` for the caller's role, and `links`
    and `explain` at a past time or for a catalogue card."""
    read = {
        module: set().union(*(s for _, _, s in _census(module).sites() if s is not None))
        for module in _handler_modules()
    }
    assert read["server.knowledge.app.catalog"] == {"lint"}
    assert read["server.knowledge.app.document_reads"] == {"links", "explain"}


def test_a_field_named_for_the_callers_role_must_be_unchecked() -> None:
    unchecked = {**UNCHECKED_CONTRACT_FIELDS, "knowledge.catalog": {}}
    problems = _problems(unchecked)
    assert len(problems) == 1
    assert problems[0].startswith("knowledge.catalog lint: server.knowledge.app.catalog:")


@pytest.mark.parametrize(
    ("source", "strings"),
    [
        ('def f(out, x):\n    out.ignored_args = ["a"] if x else None', {"a"}),
        ('def f(out):\n    out.ignored_args += ("a",)', {"a"}),
        ('def f(out):\n    out.ignored_args.append("a")', {"a"}),
        ('NAMES = ("b",)\ndef f():\n    return {"ignored_args": ["a", *NAMES]}', {"a", "b"}),
        (
            'def f():\n    names = []\n    names.append("a")\n    return Out(ignored_args=names)',
            {"a"},
        ),
        (
            "def f(out, x, y):\n"
            '    pairs = (("a", x), ("b", y))\n'
            "    if names := [n for n, sent in pairs if sent]:\n"
            "        out.ignored_args = names",
            {"a", "b"},
        ),
        ("def f(names):\n    return Out(ignored_args=names)", None),
        ("def f(out, name):\n    out.ignored_args.append(name)", None),
        ('def f(out):\n    names = ["a"]\n    fill(names)\n    out.ignored_args = names', None),
        ('def f(out):\n    names = out.ignored_args\n    names.append("a")', None),
        ('def f(out):\n    setattr(out, "ignored_args", ["a"])', None),
        ('def f(out, x):\n    out.ignored_args = [f"{x}"]', None),
    ],
)
def test_the_census_reads_literal_forms_and_names_any_other(
    source: str, strings: set[str] | None
) -> None:
    sites = [s for _, _, s in _Census(source).sites()]
    assert sites == [None if strings is None else frozenset(strings)]
