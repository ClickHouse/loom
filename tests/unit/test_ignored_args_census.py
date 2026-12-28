"""Every field a pinned op's handler module, or a module it imports, spells out when it
writes `ignored_args` is declared.

The census reads one import deep, and a copy of names that never spells one out (another
object's `ignored_args`, a parameter) is not read: such a function is listed in `UNREAD`
with the names it can write.

A name a handler writes in `ignored_args` that every SDK checks for a pinned op, the bare
name of a field of the op's row of the SDKs' table (`applied_fields()`), `f` of an entry's
`entries[].f` included, is in `NAMED_CONTRACT_FIELDS` under the row's name for it: the
caller's own request shows why it was named and the caller can leave it out
(`knowledge.get`'s `links` at a past time). A contract field the row leaves out is in
`UNCHECKED_CONTRACT_FIELDS`, left unchecked for a reason the caller cannot see
(`knowledge.catalog`'s `lint`, named for the caller's role). A transport key a handler
names, such as `knowledge.get`'s `explain`, is in the op's explicit `APPLIED_FIELDS` row,
since `applied_fields()` adds no transport key to a row. All three tables are in
`server/operations/applied_fields.py`.

The census reads the module of each pinned op's handler and every `server.` module that
module imports, one level deep: a write in a module only those modules import is not seen.
A write counts against every pinned op whose handler module is, or imports, the module
that holds it.

It is an allow-list. Every mention of `ignored_args` must be one of these shapes, and any
other raises `_Unread`, which names the function unless `UNREAD` lists it:

- a write: `x.ignored_args = v` with one target, `x.ignored_args += v`,
  `x.ignored_args.append(v)` or `.extend(v)`, `ignored_args=v` in a call,
  `{"ignored_args": v}`, or a model field `ignored_args: T = v` in a class body;
- a read: `x.ignored_args = [*(x.ignored_args or []), ...]`, which adds to the names
  already there, or the field's name among field names: in a tuple passed to a projection
  (`omit`, `omit_none`, `project`), or in the set of a `frozenset` that is only tested for
  membership or passed to a projection, where it stands or through every use of the one
  name it is assigned to, bound as below with that assignment its only one. Such a set is
  read as field names even where it picks the fields copied from another object (a
  `setattr` loop that tests each name against it, a model built from a projection of
  another's dump): the copy carries the names another write put in that object's
  `ignored_args`, which the census reads where that write is, when it reads that module.

A value `v` is a string, None, a list, tuple or set of strings, a conditional of two
such values, a `Field(default_factory=list, ...)`, or a name standing as the whole value (a
name inside a list, tuple, set or conditional is not read). A name is read when the writing
function binds it, or when no function around the write binds it and the module does.
Every binding of the name in that scope and in the functions and classes inside it must be
an assignment with one target and a value, in the scope itself: a parameter, an import, a
`def` or `class`, a type parameter, an `except ... as`, a match capture, a loop or `with`
target, a walrus, a `del`, a `global` or `nonlocal` statement, or a binding inside a
function there leaves it unread. Its uses must be `.append(v)` or `.extend(v)`, the value
of a write, or the test of an `if`.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import pytest

from scripts.codegen.common import EACH_ENTRY as EACH
from scripts.codegen.common import applied_fields
from server.operations.applied_fields import (
    APPLIED_FIELDS,
    NAMED_CONTRACT_FIELDS,
    UNCHECKED_CONTRACT_FIELDS,
)
from server.operations.arguments import TRANSPORT_KEYS, wire_fields
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

FIELD = "ignored_args"
ROOT = Path(__file__).resolve().parents[2]

# The functions, as `module:qualname`, that write `ignored_args` in a shape the census does
# not read, each with the names it can write, which are checked as those of a write it
# reads, and a comment that says why.
UNREAD: dict[str, frozenset[str]] = {
    # Copies into a stream's last event the names `routes.py` gave the answer: `loom.<key>`
    # for each key of the body's `loom` object the build does not read, never a field.
    "server.assistant.app.runtime:_ended": frozenset(),
    # `FETCH_ALWAYS`, the fields every fetch projection keeps, `ignored_args` among them;
    # the module only exports it, and `document_reads` passes it as a projection's `always`.
    "server.operations.read_projection:<module>": frozenset(),
}

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_ADDS = ("append", "extend")
_PROJECTIONS = ("omit", "omit_none", "project")
# A write's qualname, its line, and the strings it can write (None: a shape not read).
Site = tuple[str, int, frozenset[str] | None]


class _Unread(Exception):
    """A mention of `ignored_args` in a shape the census does not read."""


class _Census:
    """The places one module writes `ignored_args`, with the strings each can write."""

    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)
        self.parent = {
            child: node for node in ast.walk(self.tree) for child in ast.iter_child_nodes(node)
        }

    def sites(self) -> Iterator[Site]:
        """(qualname of the function, line, strings) per write, strings None for a mention
        of a shape the census does not read."""
        for node in ast.walk(self.tree):
            if not _names_field(node):
                continue
            try:
                written = self._written(node)
                if written is None:
                    continue
                scope = self._scope(node)
                strings = frozenset().union(*(self._strings(e, scope, set()) for e in written))
            except _Unread:
                strings = None
            yield self._qualname(node), getattr(node, "lineno", 0), strings

    def _written(self, node: ast.AST) -> list[ast.expr] | None:
        """What `node`, a mention of the field, writes into it; None for a read of one of
        the shapes the module docstring lists. _Unread for any other shape."""
        parent = self.parent[node]
        match node, parent:
            case ast.keyword(value=value), ast.Call():
                return [value]
            case ast.Constant(), ast.Dict(keys=keys, values=values) if any(
                key is node for key in keys
            ):
                return [next(value for key, value in zip(keys, values, strict=True) if key is node)]
            case ast.Constant(), (ast.Tuple() | ast.Set()) as names if self._field_names(names):
                return None
            case ast.Attribute(ctx=ast.Store()), ast.Assign(targets=[_], value=value):
                return [value]
            case ast.Attribute(ctx=ast.Store()), ast.AugAssign(op=ast.Add(), value=value):
                return [value]
            case ast.Attribute(ctx=ast.Load()), ast.Attribute(attr=attr) as method if attr in _ADDS:
                return self._added(method)
            case ast.Attribute(ctx=ast.Load()) as read, ast.BoolOp() if self._self_append(read):
                return None
            case ast.Name(ctx=ast.Store()), ast.AnnAssign(value=value) if isinstance(
                self.parent[parent], ast.ClassDef
            ):
                return [] if value is None else [value]
        raise _Unread

    def _added(self, method: ast.Attribute) -> list[ast.expr]:
        """The value `x.append(v)` or `x.extend(v)` adds, `method` being its `x.append`."""
        match self.parent.get(method):
            case ast.Call(func=func, args=[value], keywords=[]) if func is method:
                return [value]
        raise _Unread

    def _field_names(self, names: ast.Tuple | ast.Set) -> bool:
        """Whether `names` holds field names, not names ignored: a tuple passed to a
        projection, or the set of a `frozenset` read only as field names (`_as_fields`)."""
        match self.parent.get(names):
            case ast.Call(args=[arg]) as call if (
                arg is names and isinstance(names, ast.Set) and _called(call) == "frozenset"
            ):
                return self._as_fields(call)
            case ast.Call(args=args) as call if isinstance(names, ast.Tuple):
                return _called(call) in _PROJECTIONS and any(arg is names for arg in args)
        return False

    def _as_fields(self, value: ast.expr) -> bool:
        """Whether `value` is only tested for membership or passed to a projection: where it
        stands, or through every use of the one name it is assigned to (`_bound`), that
        assignment being the name's only binding, which has a use."""
        if self._field_read(value):
            return True
        match self.parent.get(value):
            case (
                ast.Assign(targets=[ast.Name(id=name)], value=bound)
                | ast.AnnAssign(target=ast.Name(id=name), value=bound)
            ) if bound is value:
                _, values, uses = self._bound(name, self._scope(value))
                only = len(values) == 1 and values[0] is value
                return only and bool(uses) and all(map(self._field_read, uses))
        return False

    def _field_read(self, node: ast.expr) -> bool:
        """Whether `node` is the right side of an `in` or `not in` test, or an argument of
        a projection."""
        match self.parent.get(node):
            case ast.Compare(ops=[ast.In() | ast.NotIn()], comparators=[right]):
                return right is node
            case ast.Call(args=args) as call:
                return _called(call) in _PROJECTIONS and any(arg is node for arg in args)
        return False

    def _self_append(self, read: ast.Attribute) -> bool:
        """Whether `read` is the `x.ignored_args` of `x.ignored_args = [*(x.ignored_args or
        []), ...]`, the same expression on both sides."""
        either = self.parent.get(read)
        starred = self.parent.get(either) if either else None
        names = self.parent.get(starred) if starred else None
        match either, starred, names, self.parent.get(names) if names else None:
            case (
                ast.BoolOp(op=ast.Or(), values=[first, ast.List(elts=[])]),
                ast.Starred(),
                ast.List(),
                ast.Assign(targets=[target], value=value),
            ) if first is read and value is names:
                return ast.unparse(target) == ast.unparse(read)
        return False

    def _strings(self, expr: ast.expr, scope: ast.AST, seen: set[str]) -> frozenset[str]:
        """Every string `expr`, written in `scope`, can put in `ignored_args`."""
        match expr:
            case ast.Constant(value=None):
                return frozenset()
            case ast.Constant(value=str(value)):
                return frozenset({value})
            case ast.List(elts) | ast.Tuple(elts) | ast.Set(elts):
                return frozenset().union(*(self._strings(e, scope, seen) for e in elts))
            case ast.IfExp(body=left, orelse=right):
                return self._strings(left, scope, seen) | self._strings(right, scope, seen)
            case ast.Starred(ast.BoolOp(values=[ast.Attribute(attr=attr), ast.List(elts=[])])):
                if attr == FIELD:
                    return frozenset()  # the names already there; `_written` checks the shape
            case ast.Call(func=ast.Name("Field" | "field"), args=[], keywords=keywords) if any(
                k.arg == "default_factory"
                and isinstance(k.value, ast.Name)
                and k.value.id == "list"
                for k in keywords
            ):
                return frozenset()
            case ast.Name(id):
                if id in seen:
                    return frozenset()
                owner, values = self._values(id, scope)
                return frozenset().union(*(self._strings(v, owner, {*seen, id}) for v in values))
        raise _Unread

    def _values(self, name: str, scope: ast.AST) -> tuple[ast.AST, list[ast.expr]]:
        """The scope that binds `name` for a read in `scope` (`_bound`), with the values it
        assigns and what its uses add."""
        owner, values, uses = self._bound(name, scope)
        return owner, [*values, *(added for use in uses for added in self._use(use))]

    def _bound(self, name: str, scope: ast.AST) -> tuple[ast.AST, list[ast.expr], list[ast.Name]]:
        """For a use of `name` in `scope`: the scope that binds it, `scope` itself or, when
        no function around the use binds it, the module; the value of each of its
        assignments; and each use of it there and in the functions inside. _Unread when a
        function around the use binds it, nothing does, or a binding of it there or in a
        function or class inside is anything but an assignment with one target and a value
        in the scope itself (`_binds`)."""
        owner = scope
        while not any(_binds(node, name) for node in _own(owner)):
            if owner is self.tree:
                raise _Unread  # nothing in the module binds it
            owner = self._scope(owner)
        if owner is not scope and owner is not self.tree:
            raise _Unread  # a function around the use binds it
        own = {node for node in _own(owner) if _binds(node, name)}
        values: list[ast.expr] = []
        for node in _inside(owner):
            if not _binds(node, name):
                continue
            match self.parent[node]:
                case (
                    ast.Assign(targets=[target], value=value)
                    | ast.AnnAssign(target=target, value=value)
                ) if target is node and node in own and value is not None:
                    values.append(value)
                case _:
                    raise _Unread
        uses = [
            node
            for node in _inside(owner)
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)
        ]
        return owner, values, uses

    def _use(self, node: ast.Name) -> list[ast.expr]:
        """What a use of a list of names adds to it: `.append(v)` or `.extend(v)` adds `v`,
        and the value of a write or the test of an `if` adds nothing. _Unread for any other
        use."""
        match self.parent[node]:
            case ast.Attribute(attr=attr) as method if attr in _ADDS:
                return self._added(method)
            case ast.If(test=test) if test is node:
                return []
        if self._is_written(node):
            return []
        raise _Unread

    def _is_written(self, node: ast.expr) -> bool:
        """Whether `node` is the value one of the write shapes writes into `ignored_args`."""
        parent = self.parent.get(node)
        match parent:
            case ast.keyword(arg=arg):
                return arg == FIELD and isinstance(self.parent.get(parent), ast.Call)
            case ast.Assign(targets=[ast.Attribute(attr=attr)], value=value):
                return attr == FIELD and value is node
            case ast.AugAssign(target=ast.Attribute(attr=attr), op=ast.Add(), value=value):
                return attr == FIELD and value is node
            case ast.AnnAssign(target=ast.Name(id=name), value=value):
                in_class = isinstance(self.parent.get(parent), ast.ClassDef)
                return name == FIELD and value is node and in_class
            case ast.Dict(keys=keys, values=values):
                return any(
                    isinstance(key, ast.Constant) and key.value == FIELD and value is node
                    for key, value in zip(keys, values, strict=True)
                )
            case ast.Call(
                func=ast.Attribute(value=ast.Attribute(attr=attr), attr=method),
                args=[arg],
                keywords=[],
            ):
                return attr == FIELD and method in _ADDS and arg is node
        return False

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


def _inside(scope: ast.AST) -> Iterator[ast.AST]:
    """Every node under `scope`, the functions and classes it defines included."""
    for child in ast.iter_child_nodes(scope):
        yield from ast.walk(child)


def _binds(node: ast.AST, name: str) -> bool:
    """Whether `node` binds `name` in the scope it stands in, or names it another scope's:
    a store or `del`, a parameter, a type parameter, an import (`*` binds every name), a
    `def` or `class`, an `except ... as`, a match capture, or a `global` or `nonlocal`
    statement."""
    match node:
        case ast.Name(id=bound, ctx=ast.Store() | ast.Del()) | ast.arg(arg=bound):
            return bound == name
        case ast.alias(name=module, asname=alias):
            return (alias or module.partition(".")[0]) in (name, "*")
        case (
            ast.FunctionDef(name=bound)
            | ast.AsyncFunctionDef(name=bound)
            | ast.ClassDef(name=bound)
            | ast.ExceptHandler(name=bound)
            | ast.MatchAs(name=bound)
            | ast.MatchStar(name=bound)
            | ast.MatchMapping(rest=bound)
            | ast.TypeVar(name=bound)
            | ast.ParamSpec(name=bound)
            | ast.TypeVarTuple(name=bound)
        ):
            return bound == name
        case ast.Global(names=names) | ast.Nonlocal(names=names):
            return name in names
    return False


def _names_field(node: ast.AST) -> bool:
    match node:
        case ast.Attribute(attr=name) | ast.Name(id=name) | ast.keyword(arg=name):
            return name == FIELD
        case ast.Constant(value=value):
            return value == FIELD
    return False


def _called(call: ast.Call) -> str | None:
    """The name a call calls: `f` of `f(...)` and of `x.f(...)`."""
    match call.func:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name
    return None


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


@functools.cache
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


@functools.cache
def _sites(module: str) -> tuple[Site, ...]:
    path = _source(module)
    assert path, module
    return tuple(_Census(path.read_text(encoding="utf-8")).sites())


def _problems(
    rows: Mapping[str, Mapping[str, str]] | None = None,
    named: Mapping[str, Mapping[str, str]] = NAMED_CONTRACT_FIELDS,
    unread: Mapping[str, frozenset[str]] = UNREAD,
    sites: Callable[[str], Iterable[Site]] = _sites,
) -> list[str]:
    """What the census finds in each module's `sites` against the tables: a mention it does
    not read in a function `unread` does not list, a name written that the op's row of
    `rows` (the SDKs' table, `applied_fields()`) checks and `named` does not declare, a
    transport key named and missing from that row, an `unread` entry with nothing unread,
    and a `named` entry no write names. The names an `unread` function lists are checked
    once, as those of a write the census reads."""
    rows = applied_fields() if rows is None else rows
    problems: list[str] = []
    writes: list[tuple[str, int, list[Operation], frozenset[str]]] = []
    unread_at: dict[str, tuple[int, list[Operation]]] = {}
    for module, ops in sorted(_scanned().items()):
        for function, line, strings in sites(module):
            where = f"{module}:{function}"
            if strings is not None:
                writes.append((where, line, ops, strings))
            elif where not in unread_at:
                unread_at[where] = (line, ops)
    for where, (line, ops) in unread_at.items():
        if where in unread:
            writes.append((where, line, ops, unread[where]))
        else:
            problems.append(
                f"{where} (line {line}) mentions {FIELD} in a shape the census does not "
                "read: write it in one of the shapes it reads, or list the function in "
                "UNREAD with the names it can write and why"
            )
    seen: set[tuple[str, str]] = set()
    for where, line, ops, strings in writes:
        for op in ops:
            problems += _undeclared(f"{where} (line {line})", op, strings, rows, named, seen)
    problems += [
        f"UNREAD lists {where}, where the census finds no mention it cannot read: the "
        "function now writes in shapes it reads, is gone, or is in a module it no longer "
        "reads"
        for where in sorted(unread.keys() - unread_at.keys())
    ]
    problems += [
        f"NAMED_CONTRACT_FIELDS lists {name} {field}, which no write names"
        for name, fields in sorted(named.items())
        for field in sorted(fields)
        if (name, field) not in seen
    ]
    return problems


def _undeclared(
    where: str,
    op: Operation,
    strings: frozenset[str],
    rows: Mapping[str, Mapping[str, str]],
    named: Mapping[str, Mapping[str, str]],
    seen: set[tuple[str, str]],
) -> list[str]:
    """What a write at `where` that can name `strings` for `op` leaves undeclared: each name
    the op's row checks, the bare name of an entry's field included, that `named` does not
    declare under the row's name for it, and each transport key the row does not hold.
    Adds to `seen` each field of the row a name stands for."""
    row = rows.get(op.name, {})
    problems: list[str] = []
    for field in sorted(row.keys() - TRANSPORT_KEYS):
        if field.removeprefix(EACH) not in strings:
            continue
        seen.add((op.name, field))
        if field not in named.get(op.name, {}):
            unchecked = (
                "take it out of the op's APPLIED_FIELDS row"
                if field.startswith(EACH)
                else "add it to UNCHECKED_CONTRACT_FIELDS"
            )
            problems.append(
                f"{op.name} {field}: {where} names {field.removeprefix(EACH)} in {FIELD}, "
                "which every SDK checks; add it to NAMED_CONTRACT_FIELDS if the request "
                f"shows why it is named, else {unchecked}, with the reason"
            )
    taken = strings & TRANSPORT_KEYS & wire_fields(op.input_model).keys()
    problems += [
        f"{op.name} {key}: {where} names the transport key in {FIELD}; add it to the "
        "op's APPLIED_FIELDS row, since applied_fields() adds no transport key to a row"
        for key in sorted(taken - row.keys())
    ]
    return problems


def test_every_contract_field_a_handler_names_is_declared() -> None:
    assert _problems() == []


def test_a_field_named_on_purpose_is_one_every_sdk_checks_with_a_reason() -> None:
    """A declared field is one of a pinned op's row of the SDKs' table, an entry's
    `entries[].f` included, and no transport key, which the op's explicit row holds."""
    rows = applied_fields()
    for name, fields in NAMED_CONTRACT_FIELDS.items():
        assert OPERATIONS_BY_NAME[name].contract, name
        for field, reason in fields.items():
            assert field in rows[name] and field not in TRANSPORT_KEYS, (name, field)
            assert reason, (name, field)


def test_the_census_reads_the_fields_the_handlers_name() -> None:
    """The census finds what the handlers write: `lint` for the caller's role, `links` and
    `explain` at a past time or for a catalogue card, and, in a module a handler imports,
    `links.derived` for a read that walks no derived link."""
    read = {
        module: set().union(*(s for _, _, s in _sites(module) if s is not None))
        for module in _scanned()
    }
    assert read["server.knowledge.app.catalog"] == {"lint"}
    assert read["server.knowledge.app.document_reads"] == {"links", "explain"}
    assert read["server.knowledge.app.item_links_read"] == {"links.derived"}


def test_a_field_named_for_the_callers_role_must_be_unchecked() -> None:
    """Were `lint` not in UNCHECKED_CONTRACT_FIELDS, the op's row would hold it."""
    rows = applied_fields()
    assert "lint" in UNCHECKED_CONTRACT_FIELDS["knowledge.catalog"]
    problems = _problems(
        rows={**rows, "knowledge.catalog": {**rows["knowledge.catalog"], "lint": ""}}
    )
    catalog = [p for p in problems if p.startswith("knowledge.catalog ")]
    assert len(catalog) == 1
    assert catalog[0].startswith("knowledge.catalog lint: server.knowledge.app.catalog:")


def test_a_field_named_on_purpose_must_be_declared() -> None:
    problems = set(_problems(named={})) - set(_problems())
    assert len(problems) == 2
    for problem in problems:
        assert problem.startswith("knowledge.get links: server.knowledge.app.document_reads:")


def test_a_transport_key_a_handler_names_is_in_the_ops_row() -> None:
    rows = applied_fields()
    assert "explain" in APPLIED_FIELDS["knowledge.get"]
    row = {k: v for k, v in rows["knowledge.get"].items() if k != "explain"}
    problems = set(_problems(rows={**rows, "knowledge.get": row}))
    problems -= set(_problems())
    assert len(problems) == 1
    assert problems.pop().startswith("knowledge.get explain: server.knowledge.app.document_reads:")


def test_a_bulk_entry_field_a_handler_names_must_be_declared() -> None:
    """Every SDK checks the bare name of an entry's field (`entries[].replaces`): a
    `knowledge.bulk_add` handler that named `replaces` would make each SDK raise for a
    call whose entries sent it."""
    handler = OPERATIONS_BY_NAME["knowledge.bulk_add"].handler.__module__
    write = ("handle", 1, frozenset({"replaces"}))

    def sites(module: str) -> tuple[Site, ...]:
        return (*_sites(module), write) if module == handler else _sites(module)

    problems = set(_problems(sites=sites)) - set(_problems())
    assert len(problems) == 1
    assert problems.pop().startswith(f"knowledge.bulk_add entries[].replaces: {handler}:handle")
    named = {**NAMED_CONTRACT_FIELDS, "knowledge.bulk_add": {"entries[].replaces": "why"}}
    assert _problems(sites=sites, named=named) == _problems()


def test_a_field_declared_named_that_no_write_names_fails() -> None:
    named = {"knowledge.get": {**NAMED_CONTRACT_FIELDS["knowledge.get"], "draft": "why"}}
    problems = set(_problems(named=named)) - set(_problems())
    assert problems == {"NAMED_CONTRACT_FIELDS lists knowledge.get draft, which no write names"}


def test_the_names_an_unread_function_lists_are_checked() -> None:
    listed = {**UNREAD, "server.assistant.app.runtime:_ended": frozenset({"question"})}
    problems = set(_problems(unread=listed)) - set(_problems())
    assert len(problems) == 1
    assert problems.pop().startswith("assistant.ask question: server.assistant.app.runtime:")


@pytest.mark.parametrize(
    "source",
    [
        'def f(d):\n    return omit_none(d, ("graph", "ignored_args"))',
        'def f(key):\n    return key not in frozenset({"graph", "ignored_args"})',
        'KEEP = frozenset({"graph", "ignored_args"})\n'
        "def f(d, key):\n    return project(d, KEEP) if key in KEEP else d",
        # A set that picks the fields copied from another object: the copy carries names
        # another write put there, which the census reads where that write is.
        'KEEP = frozenset({"graph", "ignored_args"})\ndef f(out, src):\n'
        "    for key in type(src).model_fields:\n        if key in KEEP:\n"
        "            setattr(out, key, getattr(src, key))",
        'KEEP = frozenset({"graph", "ignored_args"})\n'
        "def f(src):\n    return Out(**project(src.model_dump(), KEEP))",
    ],
)
def test_a_list_of_field_names_is_no_write(source: str) -> None:
    assert list(_Census(source).sites()) == []


@pytest.mark.parametrize(
    ("source", "strings"),
    [
        ('def f(out, x):\n    out.ignored_args = ["a"] if x else None', {"a"}),
        ('def f(out):\n    out.ignored_args += ("a",)', {"a"}),
        ('def f(out):\n    out.ignored_args.append("a")', {"a"}),
        ('NAMES = ("a", "b")\ndef f():\n    return {"ignored_args": NAMES}', {"a", "b"}),
        (
            'def f(out, x):\n    names: list[str] = []\n    if x:\n        names.append("a")\n'
            "    if names:\n        out.ignored_args = names",
            {"a"},
        ),
        ("class Out:\n    ignored_args: list[str] = Field(default_factory=list)", set()),
        ("class Out:\n    ignored_args: list[str] | None = None", set()),
        (
            "class Out:\n"
            "    ignored_args: list[str] = Field(default_factory=list, exclude_if=operator.not_)",
            set(),
        ),
        # A module name written by each of the other write shapes.
        ('NAMES = ("a",)\ndef f(out):\n    out.ignored_args.extend(NAMES)', {"a"}),
        ('NAMES = ("a",)\ndef f(out):\n    out.ignored_args += NAMES', {"a"}),
        ('NAMES = ("a",)\nclass Out:\n    ignored_args: tuple[str, ...] = NAMES', {"a"}),
        # The names already there, read only to add to them.
        ('def f(out):\n    out.ignored_args = [*(out.ignored_args or []), "a"]', {"a"}),
    ],
)
def test_the_census_reads_the_shapes_it_lists(source: str, strings: set[str]) -> None:
    assert [s for _, _, s in _Census(source).sites()] == [frozenset(strings)]


@pytest.mark.parametrize(
    "source",
    [
        "def f(names):\n    return Out(ignored_args=names)",
        "def f(out, name):\n    out.ignored_args.append(name)",
        'def f(out):\n    names = ["a"]\n    fill(names)\n    out.ignored_args = names',
        'def f(out):\n    names = out.ignored_args\n    names.append("a")',
        'def f(out):\n    setattr(out, "ignored_args", ["a"])',
        'def f(out, x):\n    out.ignored_args = [f"{x}"]',
        'def f(out, x):\n    out.ignored_args = [n for n in ("a", "b") if n != x]',
        'def f(out, x):\n    out.ignored_args = ["a"] + x',
        # A list an enclosing function builds, written in a nested function or a lambda.
        'def f(out):\n    names = []\n    names.append("a")\n'
        "    def g():\n        out.ignored_args = names\n    g()",
        'def f():\n    names = []\n    names.append("a")\n'
        "    return lambda: Out(ignored_args=names)",
        # A parameter of an enclosing function that shadows a module name.
        "names = ()\ndef f(out, names):\n    def g():\n        out.ignored_args = names\n    g()",
        # A list method taken as a value.
        'def f(out):\n    names = []\n    add = names.append\n    add("a")\n'
        "    out.ignored_args = names",
        # A chained assignment.
        'def f(out):\n    out.ignored_args = names = []\n    names.append("a")',
        # A walrus.
        'def f(out):\n    if names := ["a"]:\n        out.ignored_args = names',
        # The key among other values: a `setattr` loop and `dict([...])`.
        'def f(out, x):\n    for key, value in (("ignored_args", x),):\n'
        "        setattr(out, key, value)",
        'def f(x):\n    return dict([("ignored_args", x)])',
        # A read through `.get`, and a read the function then adds to.
        'def f(d):\n    d.get("ignored_args", []).append("a")',
        'def f(out):\n    names = out.ignored_args or []\n    names.append("a")',
        # A loop variable, a name nothing in the module binds, and one a `global` rebinds.
        'def f(out):\n    for name in ("a",):\n        out.ignored_args.append(name)',
        "from elsewhere import NAMES\ndef f(out):\n    out.ignored_args = NAMES",
        'NAMES = ()\ndef g():\n    global NAMES\n    NAMES = ("a",)\n'
        "def f(out):\n    out.ignored_args = NAMES",
        # A function inside the binding scope that rebinds the name, with or without
        # `nonlocal`.
        "def f(out):\n    names = []\n    def g():\n        nonlocal names\n"
        '        names = ["a"]\n    g()\n    out.ignored_args = names',
        "def f(out):\n    names = []\n    def g():\n"
        '        names = ["a"]\n    g()\n    out.ignored_args = names',
        # A frozenset of field names used as the names to write.
        'def f(out):\n    for key in frozenset({"ignored_args"}):\n        setattr(out, key, [])',
        'def f():\n    return dict.fromkeys(frozenset({"ignored_args"}), [])',
        # A frozenset of field names nothing in the module reads.
        'KEYS = frozenset({"graph", "ignored_args"})',
        'KEYS = frozenset({"ignored_args"})\ndef f(out):\n    for key in KEYS:\n'
        "        setattr(out, key, [])",
        # A name bound again otherwise than by an assignment: an import, a def or a class, an
        # `except ... as`, a match capture, a starred one and a mapping's rest.
        'NAMES = ("a",)\nfrom server.x import NAMES\ndef f(out):\n    out.ignored_args = NAMES',
        'NAMES = ("a",)\ndef f(out):\n    out.ignored_args = NAMES\ndef NAMES():\n    pass',
        'NAMES = ("a",)\ndef f(out):\n    out.ignored_args = NAMES\nclass NAMES:\n    pass',
        'def f(out):\n    names = ("a",)\n    try:\n        pass\n'
        "    except Exception as names:\n        pass\n    out.ignored_args = names",
        'def f(out, x):\n    names = ("a",)\n    match x:\n        case [names]:\n'
        "            pass\n    out.ignored_args = names",
        'def f(out, x):\n    names = ("a",)\n    match x:\n        case [*names]:\n'
        "            pass\n    out.ignored_args = names",
        'def f(out, x):\n    names = ("a",)\n    match x:\n        case {**names}:\n'
        "            pass\n    out.ignored_args = names",
        # A type parameter of the writing function: a type variable, a parameter
        # specification and a variadic one.
        'NAMES = ("a",)\ndef f[NAMES](out):\n    out.ignored_args = NAMES',
        'NAMES = ("a",)\ndef f[**NAMES](out):\n    out.ignored_args = NAMES',
        'NAMES = ("a",)\ndef f[*NAMES](out):\n    out.ignored_args = NAMES',
        # A frozenset of field names an import binds again, and one bound under `global`.
        'KEYS = frozenset({"ignored_args"})\nfrom server.x import KEYS\n'
        "def f(out, key):\n    return key in KEYS",
        'def setup(key):\n    global KEYS\n    KEYS = frozenset({"ignored_args"})\n'
        "    return key in KEYS\ndef fill(out):\n    for key in KEYS:\n"
        "        setattr(out, key, [])",
    ],
)
def test_any_other_shape_is_named(source: str) -> None:
    assert [s for _, _, s in _Census(source).sites()] == [None]
