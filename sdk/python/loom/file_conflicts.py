"""Identify a named lookup and its ambiguity check from an example that raised an error."""

from __future__ import annotations

import ast
import re
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations
from loom.file_selection import _ordered_anchors
from loom.file_validators import _attr, _bindings, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_CALL = re.compile(
    r"""(?<![.\w])(\w+)\.(\w+)\((['"])(\w+)\3\) (?:now |started )?"""
    r"(?:raises|throws|raising|throwing|fails with) ([A-Z]\w*)$"
)
_LOAD = re.compile(
    r"(?:after|when) (?:I|we) (?:imported|loaded|added) (?:a second|another) "
    r"(?:plugin|module|package) (?:with|defining) (?:its own |another )?(\w+), ",
    re.I,
)
_LOOK = re.compile(
    r"(?:(?:where|how) does (?:the |a )?(\w+) (?:look up|resolve|find)|"
    r"which (?:function|method|helper) (?:looks up|resolves|finds)) "
    r"(?:a |the )?([a-z]+) by (?:its |a |the )?(?:name|string)",
    re.I,
)
_CONFLICT = re.compile(
    r"(?:where is (?:the )?(?:ambiguity|duplicate name|name conflict) "
    r"(?:detected|rejected|flagged|reported)|"
    r"which (?:function|method|helper|check) (?:detects|flags|reports|rejects) "
    r"(?:the )?(?:ambiguity|duplicate name|name conflict))",
    re.I,
)


class Conflict(NamedTuple):
    owner: str
    method: str
    role: str
    error: str
    reverse: bool


def diagnostic_names(query: str) -> bool:
    """Keep a reported call and exception separate from the requested lookup."""
    if "(" not in query:
        return False
    report, sep, rest = query.partition(". ")
    return bool(
        sep
        and re.search(r"""\w+\.\w+\(['"]\w+['"]\)""", report)
        and re.search(r"\b(?:rais|throw|fail)\w* ", report)
        and not _ordered_anchors(rest)
        and (_LOOK.search(rest) or _CONFLICT.search(rest))
        and re.search(r"\band (?:where|which|how|what) ", rest, re.I)
        and re.search(r"\b(?:where|which|how) ", rest, re.I)
    )


def request(query: str) -> Conflict | None:
    if not diagnostic_names(query) or not (pair := paired_locations(query)):
        return None
    report, a, b = pair
    call = _CALL.search(report)
    if not call:
        return None
    module, owner, _, example, error = call.groups()
    if call.start():
        earlier = _LOAD.fullmatch(report[: call.start()])
        if not earlier or earlier[1] != example:
            return None
    for first, second, reverse in ((a, b, False), (b, a, True)):
        if (lookup := _LOOK.fullmatch(first)) and _CONFLICT.fullmatch(second):
            return Conflict(
                module + "." + owner, lookup[2].lower(), (lookup[1] or "").lower(), error, reverse
            )
    return None


def matches(catalog: FileCatalog, query: str) -> bool:
    example = request(query)
    if not example or len(rows := catalog._matches(example.owner)) != 1:
        return False
    method = rows[0].qualified + "::" + example.method
    return any(edge.kind == "calls" and edge.caller.qualified == method for edge in catalog._links)


def _fingerprint(owner: str, method: str, role: str, error: str) -> bytes:
    return sha256("\0".join((owner, method, role, error)).encode()).digest()


def expected(example: Conflict) -> bytes:
    return _fingerprint(*example[:4])


def _failure(fn: ast.FunctionDef) -> tuple[str, str] | None:
    """The first argument indexes a collection. Multiple results raise the reported error."""
    args = fn.args
    if fn.decorator_list or len(args.args) != 1 or args.posonlyargs or args.vararg or args.kwarg:
        return None
    key = args.args[0].arg
    steps = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match steps:
        case [
            ast.Try([fetch], [ast.ExceptHandler(ast.Name("KeyError"), _, [ast.Raise()])], [], []),
            check,
            ast.Return(),
        ]:
            pass
        case [fetch, check, ast.Return()]:
            pass
        case _:
            return None
    match fetch:
        case ast.Assign([ast.Name(group)], ast.Subscript(ast.Name(), ast.Name(index))) if (
            index == key
        ):
            pass
        case _:
            return None
    match check:
        case ast.If(
            ast.Compare(
                ast.Call(ast.Name("len"), [ast.Name(seq)], []), [ast.Gt()], [ast.Constant(limit)]
            ),
            body,
            [],
        ) if seq == group and type(limit) is int and limit == 1:
            pass
        case _:
            return None
    if len(body) not in (1, 2) or _bindings(fn)["len"]:
        return None
    switch = ""
    if len(body) == 2:
        match body[0], args.kwonlyargs, args.kw_defaults:
            case ast.If(ast.Name(flag), [ast.Return()], []), [ast.arg(param)], [
                ast.Constant(False)
            ] if flag == param and flag != group:
                switch = flag
            case _:
                return None
    elif args.kwonlyargs:
        return None
    match body[-1]:
        case ast.Raise(ast.Call(ast.Name(error)), _):
            return switch, error
    return None


class _Call(NamedTuple):
    role: str
    package: str
    module: str
    function: str
    switch: str
    checks: tuple[tuple[str, str], ...]
    types: tuple[str, ...]


def _accepts_tuple(fn: ast.FunctionDef, tree: ast.Module) -> bool:
    """Recognize sequence predicates that accept an empty tuple."""
    if fn.decorator_list or len(fn.args.args) != 1 or fn.args.posonlyargs or fn.args.kwonlyargs:
        return False
    steps = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match steps:
        case [ast.Return(test)]:
            pass
        case _:
            return False
    arg = fn.args.args[0].arg
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        match test.values:
            case [
                first,
                ast.UnaryOp(
                    ast.Not(),
                    ast.Call(ast.Name("isinstance"), [ast.Name(key), ast.Tuple(types)], []),
                ),
            ] if key == arg:
                if any(_name(t) not in {"str", "bytes"} for t in types):
                    return False
                test = first
            case _:
                return False
    match test:
        case ast.Call(ast.Name("isinstance"), [ast.Name(check), ast.Name(kind)], []) if (
            check == arg
        ):
            bound = _bindings(tree)
            if (
                bound[fn.name] != 1
                or bound["*"]
                or arg in {kind, "isinstance", "str", "bytes"}
                or any(bound[x] for x in ("isinstance", "tuple", "str", "bytes"))
            ):
                return False
            return kind == "tuple" or (
                bound[kind] == 1
                and kind == "Sequence"
                and any(
                    isinstance(s, ast.ImportFrom)
                    and s.module == "collections.abc"
                    and not s.level
                    and any(n.name == kind and not n.asname for n in s.names)
                    for s in tree.body
                )
            )
    return False


def _optional_check(
    test: ast.expr, defaults: dict[str, ast.expr | None], checks: list[tuple[str, str]]
) -> bool:
    """Require a false guard for the actual default used by the one-argument call."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        test = test.values[0]
    match test:
        case ast.Compare(ast.Name(name), [ast.IsNot()], [ast.Constant(None)]):
            default = defaults.get(name)
            return isinstance(default, ast.Constant) and default.value is None
        case ast.UnaryOp(
            ast.Not(), ast.Call(ast.Attribute(ast.Name(module), pred), [ast.Name(key)], [])
        ):
            default = defaults.get(key)
            if isinstance(default, ast.Tuple) and not default.elts:
                checks.append((module, pred))
                return True
    return False


def _field(cls: ast.ClassDef, cache: str, checks: list[tuple[str, str]]) -> str:
    """The one-argument constructor must store its input unchanged."""
    constructors = [f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name == "__init__"]
    if len(constructors) != 1 or constructors[0].decorator_list:
        return ""
    fn = constructors[0]
    args = fn.args
    if (
        args.posonlyargs
        or len(args.args) != 2
        or args.args[0].arg != "self"
        or None in args.kw_defaults
    ):
        return ""
    name = args.args[1].arg
    writes = _bindings(fn)
    if cache and (
        writes[cache] != 1
        or not any(
            isinstance(stmt, ast.AnnAssign | ast.Assign)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is None
            and _attr(stmt.target if isinstance(stmt, ast.AnnAssign) else stmt.targets[0]) == cache
            for stmt in fn.body
        )
    ):
        return ""
    if (
        writes[name] != 2
        or writes["self"] != 1
        or any(isinstance(step, (ast.Return, ast.Yield, ast.YieldFrom)) for step in ast.walk(fn))
    ):
        return ""
    if _bindings(cls)[name] or (cache and _bindings(cls)[cache]):
        return ""
    rebound = {
        n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)
    }
    optional = {
        a.arg: v
        for a, v in zip(args.kwonlyargs, args.kw_defaults, strict=True)
        if a.arg not in rebound
    }
    stored = False
    for stmt in fn.body:
        match stmt:
            case ast.Assign([attr], ast.Name(value)) if _attr(attr) == name == value:
                stored = True
            case ast.If(test, [ast.Raise()], []):
                # The checks of optional arguments must not reject the supplied string.
                if not _optional_check(test, optional, checks):
                    return ""
            case ast.Expr(ast.Constant(str())):
                continue
            case ast.Assign([a], _) | ast.AnnAssign(a, _, _, _) if _attr(a):
                continue
            case ast.Expr(ast.Call(ast.Attribute(ast.Call(ast.Name("super")), "__init__"))):
                continue
            case _:
                return ""
    return name if stored else ""


def _other_kind(test: ast.expr, var: str, imports: dict[str, str], required: list[str]) -> bool:
    """A string skips conversions for callable inputs, dictionaries and other classes."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        test = test.values[0]
    match test:
        case ast.Call(ast.Name("callable"), [ast.Name(name)], []):
            return name == var
        case ast.Call(ast.Name("isinstance"), [ast.Name(name), ast.Name(kind)], []):
            if name != var:
                return False
            if kind in imports:
                required.append(imports[kind])
                return True
            return kind in {"dict", "type"}
    return False


def _on_string(
    fn: ast.FunctionDef, cls: ast.ClassDef, checks: list[tuple[str, str]], required: list[str]
) -> ast.Call | None:
    """Stay on the string path, without descending into arbitrary nested code."""
    steps = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    slot = ""
    if steps and isinstance(steps[0], ast.If):
        cache = steps[0]
        if (
            cache.orelse
            or not isinstance(cache.test, ast.UnaryOp)
            or not isinstance(cache.test.op, ast.Not)
            or not (slot := _attr(cache.test.operand))
        ):
            return None
        steps = cache.body
    if not (field := _field(cls, slot, checks)):
        return None
    imports: dict[str, str] = {}
    while steps and isinstance(steps[0], ast.ImportFrom):
        imp = steps[0]
        if imp.level or not imp.module:
            return None
        for e in imp.names:
            if e.asname or e.name in imports or e.name == "*":
                return None
            imports[e.name] = imp.module + "." + e.name
        steps = steps[1:]
    match steps:
        case [ast.Assign([ast.Name(local)], attr), *_] if _attr(attr) == field:
            pass
        case _:
            return None
    steps = steps[1:]
    while steps and isinstance(steps[0], ast.If):
        step = steps[0]
        if _other_kind(step.test, local, imports, required):
            steps = step.orelse or steps[1:]
            continue
        match step:
            case ast.If(
                ast.UnaryOp(
                    ast.Not(), ast.Call(ast.Name("isinstance"), [ast.Name(value), types], [])
                ),
                [ast.Raise()],
                [ast.Assign(_, ast.Call(args=[ast.Name(sent)]) as call)],
            ) if value == local == sent:
                kinds = types.elts if isinstance(types, ast.Tuple) else [types]
                if [_name(t) for t in kinds] in (["str"], ["str", "bytes"], ["bytes", "str"]):
                    return call
        break
    return None


def _forwarded(fn: ast.FunctionDef, cls: ast.ClassDef, tree: ast.Module) -> _Call | None:
    """Follow a constructor argument through its field to a string lookup."""
    if (
        len(cls.bases) != 1
        or not (base := _name(cls.bases[0]))
        or len(fn.decorator_list) != 1
        or _name(fn.decorator_list[0]) != "property"
        or fn.args.posonlyargs
        or [arg.arg for arg in fn.args.args] != ["self"]
        or fn.args.kwonlyargs
        or (members := _bindings(cls))[fn.name] != 1
        or members["__init__"] != 1
        or members["property"]
    ):
        return None
    checks: list[tuple[str, str]] = []
    required: list[str] = []
    call = _on_string(fn, cls, checks, required)
    if (
        not call
        or not isinstance(call.func, ast.Attribute)
        or not (alias := _name(call.func.value))
    ):
        return None
    local, module = _bindings(fn), _bindings(tree)
    if (
        module[alias] != 1
        or local[alias]
        or local["self"] != 1
        or module[cls.name] != 1
        or module[fn.name]
        or module["__init__"]
        or module[call.func.attr]
        or module["property"]
        or any(
            local[name] or module[name]
            for name in ("str", "bytes", "dict", "callable", "type", "isinstance", "*")
        )
        or any(isinstance(step, (ast.Yield, ast.YieldFrom)) for step in ast.walk(fn))
    ):
        return None
    switch = ""
    if call.keywords:
        match call.keywords:
            case [ast.keyword(str() as kw, ast.Constant(False))]:
                switch = kw
            case _:
                return None
    for imp in tree.body:
        if isinstance(imp, ast.ImportFrom) and imp.level in (0, 1):
            for entry in imp.names:
                if (entry.asname or entry.name) == alias:
                    if imp.level and imp.module:
                        return None
                    return _Call(
                        base.lower(),
                        imp.module or "",
                        entry.name,
                        call.func.attr,
                        switch,
                        tuple(checks),
                        tuple(required),
                    )
    return None


def _concrete(tree: ast.Module, fn: ast.FunctionDef, error: str) -> bool:
    """Ignore type-only overload declarations preceding a single implementation."""
    module = _bindings(tree)
    if (
        module["len"]
        or module["*"]
        or module[error] != 1
        or _bindings(fn)[error]
        or any(isinstance(step, (ast.Yield, ast.YieldFrom)) for step in ast.walk(fn))
        or not any(
            isinstance(imp, ast.ImportFrom)
            and any(n.name == error and not n.asname for n in imp.names)
            for imp in tree.body
        )
    ):
        return False
    return only_implementation(tree, fn, module[fn.name])


def only_implementation(scope: ast.Module | ast.ClassDef, fn: ast.FunctionDef, count: int) -> bool:
    """Only preceding overload stubs can share the implementation's name."""
    if count == 1:
        return True
    for node in scope.body:
        if node is fn:
            break
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == fn.name
            and len(node.decorator_list) == 1
            and isinstance(dec := node.decorator_list[0], ast.Attribute)
            and _name(dec.value) == "typing"
            and dec.attr == "overload"
            and len(node.body) == 1
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and node.body[0].value.value is Ellipsis
        ):
            count -= 1
    return count == 1


class ConflictIndex:
    def __init__(self, catalog: FileCatalog) -> None:
        self._catalog = catalog
        self._types: set[str] = set()
        self._tuple_checks: set[_Declaration] = set()
        self._calls: dict[_Declaration, _Call] = {}
        self._failures: dict[_Declaration, tuple[str, str]] = {}

    def scope(self, path: str, tree: ast.Module) -> None:
        """Only local concrete classes with ordinary instance checks can exclude a string."""
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        if not classes:
            return
        prefix = path[:-3].replace("/", ".").removeprefix("src.") + "."
        bound = _bindings(tree)
        for name, cls in classes.items():
            if cls.decorator_list or cls.bases or bound[name] != 1:
                continue
            if cls.keywords:
                if len(cls.keywords) != 1 or cls.keywords[0].arg != "metaclass":
                    continue
                meta = classes.get(_name(cls.keywords[0].value))
                if (
                    not meta
                    or meta.decorator_list
                    or meta.keywords
                    or [_name(t) for t in meta.bases] not in (["type"], ["ABCMeta"])
                    or _bindings(meta)["__instancecheck__"]
                ):
                    continue
            if _bindings(cls)["__subclasshook__"]:
                continue
            self._types.add(prefix + name)

    def record(
        self, row: _Declaration, fn: ast.FunctionDef, tree: ast.Module, cls: ast.ClassDef | None
    ) -> None:
        if row.tier != "treesitter":
            return
        if cls:
            if fn.decorator_list and (call := _forwarded(fn, cls, tree)):
                self._calls[row] = call
        elif (failure := _failure(fn)) and _concrete(tree, fn, failure[1]):
            self._failures[row] = failure
        elif _accepts_tuple(fn, tree):
            self._tuple_checks.add(row)

    def keys(self, caller: _Declaration, target: _Declaration) -> tuple[bytes, ...]:
        call = self._calls.get(caller)
        failure = self._failures.get(target)
        if not call or not failure or call.switch != failure[0] or target.name != call.function:
            return ()
        if caller.path.rpartition("/")[0] + "/" + call.module + ".py" != target.path:
            return ()
        parts = caller.qualified.split("::")
        if len(parts) != 3 or parts[0] != caller.path[:-3].replace("/", "."):
            return ()
        if call.package and call.package != parts[0].removeprefix("src.").rpartition(".")[0]:
            return ()
        if any(
            name not in self._types or len(self._catalog._matches(name)) != 1 for name in call.types
        ):
            return ()
        if call.checks:
            init = parts[0] + "::" + parts[1] + "::__init__"
            guards = {
                (edge.target.path.rpartition("/")[2].removesuffix(".py"), edge.target.name)
                for edge in self._catalog._links
                if edge.kind == "calls"
                and edge.caller.qualified == init
                and edge.target in self._tuple_checks
                and edge.target.path.rpartition("/")[0] == caller.path.rpartition("/")[0]
            }
            if not guards.issuperset(call.checks):
                return ()
        owner = parts[0].split(".")[-1] + "." + parts[1]
        if len(rows := self._catalog._matches(owner)) != 1 or rows[0].qualified != "::".join(
            parts[:2]
        ):
            return ()
        return tuple(_fingerprint(owner, caller.name, role, failure[1]) for role in (call.role, ""))
