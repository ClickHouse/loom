"""Locate the registration and the ordered calls that update one value."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations, registration_order
from loom.file_local_calls import _instances, _mutations, source_tree
from loom.file_lookups import _body
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, _ordered_anchors
from loom.file_subjects import _module_path, _scope
from loom.file_validators import _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_SCOPE = r"(?:local|temporary|one[- ]off|per[- ](?:request|item|call)|request[- ]local)"
_SHARED = r"(?:global|shared|(?:app|application|system)[- ]wide)"
_KIND = r"(?:callback|handler|hook|filter|listener)"
_ACCESSORS = frozenset({"__getattribute__", "__setattr__", "__getattr__"})
_REGISTER = re.compile(
    rf"where (?:is|was) (?:the )?(?:({_SCOPE}|{_SHARED}) {_KIND}|(\w+)(?: {_KIND})?) "
    r"(?:registered|stored|added|appended)",
    re.I,
)
_ORDER = re.compile(
    r"(?:(?:what|where|how|which (?:function|method|file|code)) "
    r"(?:(?:is|does) )?(?:(?:decide|determine|control|set)s? )?)?"
    rf"(?:(?:which (?:one|{_KIND}) (?:runs|executes|(?:is|will be) (?:called|invoked)) "
    r"(?:first|last))|"
    rf"(?:the |their )?(?:{_KIND} |execution |invocation |call )?order(?: of (?:the )?{_KIND}s)?"
    r"(?: (?:decided|determined|set|controlled))?)",
    re.I,
)


class Site(NamedTuple):
    local: _Declaration
    shared: _Declaration
    dispatch: _Declaration


class Request(NamedTuple):
    writers: frozenset[_Declaration]
    subject: str
    shared: str
    reverse: bool

    def paths(self, query: str, sites: tuple[Site, ...]) -> tuple[str, ...]:
        found = [s for s in sites if self.writers == {s.local, s.shared}]
        if len(found) != 1:
            return ()
        local, shared, reader = found[0]
        if self.shared and self.shared != shared.name:
            return ()
        writer = shared if self.subject == shared.name else local
        paths = tuple(dict.fromkeys((writer.path, reader.path)))
        return _locations(query, paths[::-1] if self.reverse else paths)


def _within_budget(catalog: FileCatalog) -> bool:
    # Deferred reads fetch the entire checked snapshot. Eager construction
    # verifies each byte count against the same metadata before parsing.
    total = 0
    for module in catalog._modules:
        if module.size_bytes is None or module.size_bytes < 0:
            return False
        total += module.size_bytes
    return total <= 1024 * 1024


def needs_order(query: str) -> bool:
    return registration_order(query) and len(_ordered_anchors(query)) >= 2


def request(catalog: FileCatalog, query: str) -> Request | None:
    pair = paired_locations(query)
    if (
        not pair
        or not _within_budget(catalog)
        or not pair.report
        or _EXCLUSION.search(query)
        or _OTHER_INTENT.search(query)
        or re.search(r"\b(?:not|no|never|only|or|instead|except|unless|without|if)\b", query, re.I)
        or not re.fullmatch(r"[A-Za-z0-9_ ,.'?-]+", query)
    ):
        return None
    names = _ordered_anchors(pair.report)
    if (
        len(names) != 2
        or names != _ordered_anchors(query)
        or not all(n.isidentifier() for n in names)
    ):
        return None
    reverse = bool(_ORDER.fullmatch(pair.first))
    registration, order = (pair.second, pair.first) if reverse else (pair.first, pair.second)
    match = _REGISTER.fullmatch(registration)
    if not match or not _ORDER.fullmatch(order):
        return None
    rows = []
    shared: set[str] = set()
    for name, other in (names, names[::-1]):
        owners = catalog._matches(name)
        if (
            len(owners) != 1
            or not owners[0].path.endswith(".py")
            or owners[0].kind not in ("function", "method")
            or owners[0].tier != "treesitter"
        ):
            return None
        rows.append(owners[0])
        if re.search(rf"\b{_SHARED} {name}\b", pair.report, re.I):
            shared.add(name)
        if re.search(rf"\b{_SCOPE} {name}\b", pair.report, re.I):
            shared.add(other)
    if len(shared) > 1 or not _locations(query, tuple(r.path for r in rows)):
        return None
    common = next(iter(shared), "")
    if match[1]:
        if not common:
            return None
        subject = (
            common
            if re.fullmatch(_SHARED, match[1], re.I)
            else next(n for n in names if n != common)
        )
    else:
        subject = match[2]
    return Request(frozenset(rows), subject, common, reverse) if subject in names else None


class _Class(NamedTuple):
    row: _Declaration
    node: ast.ClassDef


class _Index:
    def __init__(self, catalog: FileCatalog, trees: dict[str, ast.Module]) -> None:
        self.catalog = catalog
        self.trees = trees
        self.paths = set(trees)
        self.members: dict[ast.ClassDef, Counter[str]] = {}
        self.methods: dict[tuple[ast.ClassDef, str], ast.FunctionDef] = {}
        self.classes: dict[str, _Class] = {}
        self.names: dict[str, Counter[str]] = {}
        self.writes: Counter[tuple[str, str]] = Counter()
        self.chains: dict[_Class, list[_Class]] = {}
        for path, tree in trees.items():
            receivers = _instances(tree)
            for receiver, field in _mutations(tree):
                # A write to another class's own field cannot mask this one.
                owner = receivers.get(receiver, "") if isinstance(receiver, ast.Name) else ""
                if field in ("__class__", "__dict__") or field in _ACCESSORS:
                    field = "*"
                self.writes[owner, field] += 1
            names = _bindings(tree, namespace_only=True)
            names.update(_scope(tree).redirected)
            self.names[path] = names
            if names["*"] or not _module_path(path, self.paths):
                continue
            for cls in tree.body:
                if not isinstance(cls, ast.ClassDef) or cls.keywords or cls.decorator_list:
                    continue
                if names[cls.name] != 1 or len(catalog._owners.get(cls.name, ())) != 1:
                    continue
                row = self.row(path, cls)
                names_in_class = _bindings(cls)
                if row and _ACCESSORS.isdisjoint(names_in_class):
                    self.members[cls] = names_in_class
                    for method in cls.body:
                        if isinstance(method, ast.FunctionDef):
                            self.methods[cls, method.name] = method
                    self.classes[cls.name] = _Class(row, cls)

    def row(
        self, path: str, node: ast.FunctionDef | ast.ClassDef, owner: str = ""
    ) -> _Declaration | None:
        qualified = (owner or path[:-3].replace("/", ".")) + "::" + node.name
        rows = [r for r in self.catalog._owners.get(node.name, ()) if r.qualified == qualified]
        kinds = ("class",) if isinstance(node, ast.ClassDef) else ("function", "method")
        if len(rows) != 1:
            return None
        row = rows[0]
        return (
            row
            if row.tier == "treesitter"
            and row.kind in kinds
            and (row.path, row.start, row.end) == (path, node.lineno, node.end_lineno)
            else None
        )

    def replaced(self, name: str) -> bool:
        # An unscoped attribute write can replace a module export before import.
        return bool(self.writes["", name] or self.writes["", "*"])

    def unique(self, path: str, name: str) -> bool:
        return self.names[path][name] == 1 and not self.names[path]["*"] and not self.replaced(name)

    def imports(self, path: str, name: str, module: str) -> bool:
        return self.unique(path, name) and any(
            isinstance(s, ast.ImportFrom)
            and not s.level
            and s.module == module
            and any(a.name == name and not a.asname for a in s.names)
            for s in self.trees[path].body
        )

    def typing_member(self, path: str, expr: ast.expr, member: str) -> bool:
        if not isinstance(expr, ast.Attribute) or expr.attr != member or self.replaced(member):
            return False
        alias = _name(expr.value)
        return self.unique(path, alias) and any(
            isinstance(step, ast.Import)
            and any(a.name == "typing" and (a.asname or a.name) == alias for a in step.names)
            for step in self.trees[path].body
        )

    def sibling(self, path: str, name: str, *, typing: bool = False) -> str:
        if not self.unique(path, name):
            return ""
        for stmt in self.trees[path].body:
            body = [stmt]
            if (
                typing
                and isinstance(stmt, ast.If)
                and self.typing_member(path, stmt.test, "TYPE_CHECKING")
            ):
                body = stmt.body
            for step in body:
                if not isinstance(step, ast.ImportFrom) or step.level != 1 or not step.module:
                    continue
                if any(a.name == name and not a.asname for a in step.names):
                    module = path.rpartition("/")[0] + "/" + step.module.replace(".", "/") + ".py"
                    if module in self.paths and _module_path(module, self.paths):
                        return module
        return ""

    def resolve(self, path: str, name: str, *, typing: bool = False) -> _Class | None:
        cls = self.classes.get(name)
        if (
            cls
            and not self.replaced(name)
            and (cls.row.path == path or cls.row.path == self.sibling(path, name, typing=typing))
        ):
            return cls
        return None

    def masks(self, chain: list[_Class], field: str) -> bool:
        return any(self.members[base.node][field] or self.changes(base, field) for base in chain)

    def changes(self, owner: _Class, name: str) -> int:
        return sum(
            self.writes[scope, key] for scope in (owner.node.name, "") for key in (name, "*")
        )

    def member(self, owner: _Class, name: str) -> ast.FunctionDef | None:
        # A base initializer can shadow a method on the instance.
        if (
            self.members[owner.node][name] != 1
            or not (chain := self.lineage(owner))
            or any(self.changes(base, name) for base in chain)
        ):
            return None
        fn = self.methods.get((owner.node, name))
        return fn if fn and self.row(owner.row.path, fn, owner.row.qualified) else None

    def lineage(self, owner: _Class) -> list[_Class]:
        if owner not in self.chains:
            self.chains[owner] = self._lineage(owner)
        return self.chains[owner]

    def _lineage(self, owner: _Class) -> list[_Class]:
        chain: list[_Class] = []
        while owner not in chain and len(chain) < 8:
            chain.append(owner)
            if not owner.node.bases:
                return chain
            if len(owner.node.bases) != 1:
                break
            base = self.resolve(owner.row.path, _name(owner.node.bases[0]))
            if not base:
                break
            owner = base
        return []


def _args(fn: ast.FunctionDef) -> tuple[str, ...]:
    args = fn.args
    names = tuple(a.arg for a in args.args)
    if (
        args.vararg
        or args.kwarg
        or args.kwonlyargs
        or args.posonlyargs
        or len(set(names)) != len(names)
    ):
        return ()
    return names


def _field(value: ast.expr, receiver: str) -> str:
    return value.attr if isinstance(value, ast.Attribute) and _name(value.value) == receiver else ""


def _initializer(index: _Index, cls: _Class) -> ast.FunctionDef | None:
    init = index.member(cls, "__init__")
    if not init or init.decorator_list or not init.args.args or init.args.args[0].arg != "self":
        return None
    if any(
        isinstance(n, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom)) for n in ast.walk(init)
    ):
        return None
    if _bindings(init)["self"] != 1 or any(
        field == "*" for _, field in _mutations(ast.Module(init.body, []))
    ):
        return None
    return init


def _inherits(index: _Index, cls: _Class, field: str, name: str) -> bool:
    bindings = index.members[cls.node]
    if bindings[field] or bindings[name] or index.changes(cls, field) or index.changes(cls, name):
        return False
    if not bindings["__init__"]:
        return True
    if not (init := _initializer(index, cls)):
        return False
    match _body(init)[:1]:
        case [ast.Expr(ast.Call(ast.Attribute(ast.Call(ast.Name("super"), [], []), "__init__")))]:
            return not (
                index.names[cls.row.path]["super"]
                or index.replaced("super")
                or _bindings(init)["super"]
            )
    return False


def _initialized(index: _Index, cls: _Class, field: str, keyed: bool) -> bool:
    init = _initializer(index, cls)
    if not init or index.changes(cls, field) != 1 or index.members[cls.node][field]:
        return False
    bindings = _bindings(init)
    if bindings[field] != 1:
        return False
    for stmt in init.body:
        match stmt:
            case ast.Assign([target], value) | ast.AnnAssign(target, _, value):
                if _field(target, "self") != field:
                    continue
                if not keyed:
                    return isinstance(value, ast.List) and not value.elts
                match value:
                    case ast.Dict([], []):
                        return True
                    case ast.Call(ast.Name("defaultdict"), [ast.Name("list")], []):
                        return (
                            index.imports(cls.row.path, "defaultdict", "collections")
                            and not bindings["defaultdict"]
                            and not bindings["list"]
                            and not index.names[cls.row.path]["list"]
                            and not index.replaced("list")
                        )
    return False


def _forwards(index: _Index, path: str, decorator: ast.expr) -> bool:
    """A setup decorator must return a wrapper that calls the decorated method."""
    name = _name(decorator)
    tree = index.trees[path]
    if not name or not index.unique(path, name):
        return False
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != name or fn.decorator_list:
            continue
        if len(args := _args(fn)) != 1 or not index.row(path, fn):
            return False
        match _body(fn):
            case [ast.Return(ast.Name(identity))]:
                return identity == args[0]
            case [*prefix, ast.FunctionDef() as wrapped, ast.Return(out)]:
                bindings = _bindings(fn)
                match prefix:
                    case []:
                        pass
                    case [
                        ast.Assign([ast.Name()], ast.Attribute(ast.Name(source), "__name__"))
                    ] if source == args[0]:
                        pass
                    case _:
                        return False
                if (
                    isinstance(out, ast.Call)
                    and isinstance(out.func, ast.Attribute)
                    and not bindings[_name(out.func.value)]
                    and index.typing_member(path, out.func, "cast")
                    and len(out.args) == 2
                    and not out.keywords
                ):
                    out = out.args[1]
                if (
                    isinstance(out, ast.Call)
                    and _name(out.func) == "update_wrapper"
                    and index.imports(path, "update_wrapper", "functools")
                ):
                    if list(map(_name, out.args)) != [wrapped.name, args[0]] or out.keywords:
                        return False
                    out = out.args[0]
                if (
                    _name(out) != wrapped.name
                    or wrapped.decorator_list
                    or bindings[args[0]] != 1
                    or bindings[wrapped.name] != 1
                    or bindings["update_wrapper"]
                    or _bindings(wrapped)[args[0]]
                ):
                    return False
                body = _body(wrapped)
                if not all(
                    isinstance(s, ast.Expr)
                    and isinstance(s.value, ast.Call)
                    and isinstance(s.value.func, ast.Attribute)
                    and _name(s.value.func.value) == "self"
                    and all(isinstance(a, ast.Name) for a in s.value.args)
                    and not s.value.keywords
                    for s in body[:-1]
                ):
                    return False
                match body[-1:]:
                    case [
                        ast.Return(
                            ast.Call(
                                ast.Name(call),
                                [ast.Name(first), ast.Starred(ast.Name(rest))],
                                [ast.keyword(None, ast.Name(kw))],
                            )
                        )
                    ]:
                        a = wrapped.args
                        return (
                            call == args[0]
                            and [p.arg for p in a.args] == [first]
                            and a.vararg is not None
                            and a.vararg.arg == rest
                            and a.kwarg is not None
                            and a.kwarg.arg == kw
                        )
    return False


def _context(
    index: _Index,
    path: str,
    prefix: list[ast.stmt],
    cls: _Class,
    receiver: str,
    names: Counter[str],
) -> bool:
    """Resolve a context lookup through its declared variable type."""
    match prefix:
        case [
            ast.Assign(
                [ast.Name(name)],
                ast.Call(ast.Attribute(ast.Name(slot), "get"), [ast.Constant(None)], []),
            ),
            ast.If(test, [ast.Raise()], []),
        ] if name == receiver and not names[slot]:
            if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
                if (
                    len(test.values) != 2
                    or not isinstance(test.values[1], ast.UnaryOp)
                    or not isinstance(test.values[1].op, ast.Not)
                    or not _field(test.values[1].operand, receiver)
                ):
                    return False
                test = test.values[0]
            match test:
                case ast.Compare(ast.Name(subject), [ast.Is()], [ast.Constant(None)]) if (
                    subject == receiver
                ):
                    pass
                case _:
                    return False
            origin = index.sibling(path, slot)
            if (
                not origin
                or not index.unique(origin, slot)
                or not index.imports(origin, "ContextVar", "contextvars")
            ):
                return False
            for statement in index.trees[origin].body:
                match statement:
                    case ast.AnnAssign(
                        ast.Name(var),
                        ast.Subscript(ast.Name("ContextVar"), ast.Name(owner)),
                        ast.Call(ast.Name("ContextVar"), [ast.Constant(str())], []),
                    ) if var == slot:
                        return index.resolve(origin, owner, typing=True) == cls
    return False


def _writer(
    index: _Index,
    cls: _Class,
    fn: ast.FunctionDef,
    field: str,
    *,
    keyed: bool,
    free: bool,
) -> _Declaration | None:
    path = cls.row.path
    if free:
        if fn.decorator_list or not index.unique(path, fn.name):
            return None
    elif index.member(cls, fn.name) is not fn or (
        fn.decorator_list
        and (
            len(fn.decorator_list) != 1
            or index.members[cls.node][_name(fn.decorator_list[0])]
            or not _forwards(index, path, fn.decorator_list[0])
        )
    ):
        return None
    match _body(fn):
        case [
            *prefix,
            ast.Expr(ast.Call(ast.Attribute(dest, "append"), [ast.Name(cb)], [])),
            ast.Return(ast.Name(result)),
        ] if cb == result:
            if keyed:
                match dest:
                    case ast.Call(
                        ast.Attribute(mapping, "setdefault"), [ast.Constant(None), ast.List([])], []
                    ):
                        dest = mapping
                    case _:
                        return None
            if (
                not isinstance(dest, ast.Attribute)
                or dest.attr != field
                or not (receiver := _name(dest.value))
            ):
                return None
            args = _args(fn)
            names = _bindings(fn)
            if receiver == cb or names[cb] != 1 or names[receiver] != 1:
                return None
            if free:
                if args == (cb,):
                    if not _context(index, path, prefix, cls, receiver, names):
                        return None
                elif (
                    args != (receiver, cb)
                    or prefix
                    or _name(fn.args.args[0].annotation) != cls.node.name
                ):
                    return None
            elif args != ("self", cb) or receiver != "self" or prefix:
                return None
            return index.row(path, fn, "" if free else cls.row.qualified)
    return None


def _writers(
    index: _Index, cls: _Class, field: str, *, keyed: bool = False, local: bool = False
) -> list[_Declaration]:
    if not _initialized(index, cls, field, keyed):
        return []
    candidates = [(cls.node.body, False)]
    if local:
        candidates.append((index.trees[cls.row.path].body, True))
    return [
        row
        for body, free in candidates
        for fn in body
        if isinstance(fn, ast.FunctionDef)
        and len(fn.body) >= 2
        and isinstance(fn.body[-2], ast.Expr)
        and isinstance(fn.body[-1], ast.Return)
        and isinstance(fn.body[-2].value, ast.Call)
        and isinstance(fn.body[-2].value.func, ast.Attribute)
        and fn.body[-2].value.func.attr == "append"
        and (row := _writer(index, cls, fn, field, keyed=keyed, free=free))
    ]


def _adapter(index: _Index, owner: _Class, name: str) -> bool:
    """The plain-callback branch must return the argument itself."""
    fn = index.member(owner, name)
    if not fn or fn.decorator_list or len(args := _args(fn)) != 2 or args[0] != "self":
        return False
    match _body(fn):
        case [ast.Return(ast.Name(result))]:
            return result == args[1]
        case [
            ast.If(
                ast.Call(ast.Name("iscoroutinefunction"), [ast.Name(test)], []),
                [
                    ast.Return(
                        ast.Call(ast.Attribute(ast.Name("self"), adapt), [ast.Name(other)], [])
                    )
                ],
                [],
            ),
            ast.Return(ast.Name(result)),
        ]:
            return (
                test == other == result == args[1]
                and test != "iscoroutinefunction"
                and adapt != name
                and index.member(owner, adapt) is not None
                and index.imports(owner.row.path, "iscoroutinefunction", "inspect")
            )
    return False


def _applies(loop: ast.For, value: str, context: str) -> str | None:
    item = _name(loop.target)
    if not item or item in (value, context, "self") or loop.orelse:
        return None
    match loop.body:
        case [ast.Assign([ast.Name(out)], ast.Call(operation, [ast.Name(arg)], []))] if (
            out == arg == value
        ):
            if _name(operation) == item:
                return ""
            match operation:
                case ast.Call(adapter, [ast.Name(cb)], []) if cb == item:
                    return _field(adapter, "self") or None
    return None


class _Loop(NamedTuple):
    loop: ast.For
    field: str
    keyed: bool


def _shared_loop(
    index: _Index, path: str, fn: ast.FunctionDef, outer: ast.For, context: str
) -> _Loop | None:
    """A keyed list must include the same default key as the registration."""
    loop, field, key = outer, "", ""
    names = _bindings(fn)
    if outer.orelse:
        return None
    match outer.body:
        case [
            ast.If(ast.Compare(ast.Name(test), [ast.In()], [registry]), [ast.For() as inner], [])
        ]:
            key = _name(outer.target)
            field = _field(registry, "self")
            if not key or key != test or names[key] != 1 or not field:
                return None
            match outer.iter:
                case ast.Call(ast.Name("chain"), [seq, ast.Tuple([ast.Constant(None)])], []):
                    if not index.imports(path, "chain", "itertools") or names["chain"]:
                        return None
                    while isinstance(seq, ast.Attribute):
                        seq = seq.value
                    if _name(seq) != context:
                        return None
                case _:
                    return None
            loop = inner
    iterable = loop.iter
    match iterable:
        case ast.Call(ast.Name("reversed"), [seq], []):
            if names["reversed"] or index.names[path]["reversed"] or index.replaced("reversed"):
                return None
            iterable = seq
    if key:
        match iterable:
            case ast.Subscript(mapping, ast.Name(slot)) if (
                slot == key and _field(mapping, "self") == field
            ):
                return _Loop(loop, field, True)
        return None
    return _Loop(loop, plain, False) if (plain := _field(iterable, "self")) else None


def _loops(fn: ast.FunctionDef) -> tuple[ast.For, ast.For] | None:
    body = _body(fn)
    if (
        len(body) not in (3, 4)
        or not isinstance(body[0], ast.For)
        or not isinstance(body[1], ast.For)
    ):
        return None
    args = _args(fn)
    if len(args) != 3 or args[0] != "self" or fn.decorator_list:
        return None
    if not isinstance(body[-1], ast.Return) or _name(body[-1].value) != args[2]:
        return None
    if len(body) == 4:
        # A final side effect may use the result, but cannot choose or replace it.
        match body[2]:
            case ast.If(ast.UnaryOp(ast.Not(), ast.Call()), [ast.Expr(ast.Call())], []):
                if any(
                    isinstance(n, (ast.NamedExpr, ast.Yield, ast.YieldFrom))
                    for n in ast.walk(body[2])
                ):
                    return None
            case _:
                return None
    return body[0], body[1]


def _sites(
    index: _Index, owner: _Class, fn: ast.FunctionDef, first: ast.For, second: ast.For
) -> list[Site]:
    path = owner.row.path
    _, context, value = _args(fn)
    label = _name(fn.args.args[1].annotation)
    if index.members[owner.node][label]:
        return []
    ctx = index.resolve(path, label)
    reader = index.row(path, fn, owner.row.qualified)
    if not reader or not ctx or ctx == owner or index.member(owner, fn.name) is not fn:
        return []
    local = _field(first.iter, context)
    if (
        not local
        or not (shared := _shared_loop(index, path, fn, second, context))
        or local == shared.field
    ):
        return []
    adapter = _applies(first, value, context)
    if (
        adapter is None
        or adapter != _applies(shared.loop, value, context)
        or (adapter and not _adapter(index, owner, adapter))
    ):
        return []
    lineage = index.lineage(owner)
    local_chain = index.lineage(ctx)
    if not lineage or ctx in lineage or not local_chain or index.masks(local_chain[1:], local):
        return []
    local_sites = _writers(index, ctx, local, local=True)
    shared_sites = [
        s
        for i, cls in enumerate(lineage)
        if not index.masks(lineage[i + 1 :], shared.field)
        for s in _writers(index, cls, shared.field, keyed=shared.keyed)
        if all(_inherits(index, child, shared.field, s.name) for child in lineage[:i])
    ]
    if len(local_sites) * len(shared_sites) > 16:
        return []
    return [Site(a, b, reader) for a in local_sites for b in shared_sites]


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Site, ...]:
    """Use checked modules only during construction. Keep declaration identities."""
    if (
        not sources
        or not _within_budget(catalog)
        or not any("append" in text for path, text in sources.items() if path.endswith(".py"))
    ):
        return ()
    try:
        parsed = {
            path: source_tree(path, sources, trees) for path in sources if path.endswith(".py")
        }
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return ()
    readers = [
        (path, cls, fn, loops)
        for path, tree in parsed.items()
        for cls in tree.body
        if isinstance(cls, ast.ClassDef)
        for fn in cls.body
        if isinstance(fn, ast.FunctionDef)
        if (loops := _loops(fn))
    ]
    if not 1 <= len(readers) <= 16:
        return ()
    index = _Index(catalog, parsed)
    return tuple(
        site
        for path, cls, fn, loops in readers
        if (owner := index.resolve(path, cls.name)) and owner.node is cls
        for site in _sites(index, owner, fn, *loops)
    )
