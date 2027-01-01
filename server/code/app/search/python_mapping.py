"""Link a literal mapping argument to the key a Python dispatcher compares."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.python_bindings import binding_counts

_Resolve = Callable[[str], tuple[bool, ast.FunctionDef | None]]


def _input(fn: ast.FunctionDef, query: str) -> tuple[str, str, ast.expr] | None:
    calls = re.findall(rf"\b{re.escape(fn.name)}\s*(\([^()]*\))", query)
    if len(calls) != 1 or len(calls[0]) > MAX_BODY_CHARS:
        return None
    try:
        expr = ast.parse(fn.name + calls[0], mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return None
    if not isinstance(expr, ast.Call) or len(expr.keywords) + len(expr.args) != 1:
        return None
    args = fn.args
    if expr.keywords:
        param = expr.keywords[0].arg
        if not param or param not in {a.arg for a in (*args.args, *args.kwonlyargs)}:
            return None
        value = expr.keywords[0].value
    else:
        positional = [a.arg for a in (*args.posonlyargs, *args.args) if a.arg != "self"]
        if not positional:
            return None
        param, value = positional[0], expr.args[0]
    # Nested literals and **kwargs cannot establish the outer key.
    if param != "self" and binding_counts(ast.walk(fn))[param] == 1:
        match value:
            case ast.Dict(keys=[ast.Constant(value=str(key))], values=[item]):
                return param, key, item
    return None


def _merged(fn: ast.FunctionDef, source: str, target: str, key: str) -> bool:
    # A method can merge options into defaults and normalize the same key
    # before passing the mapping on. Require both operations in the source.
    merged = 0
    reads: list[int] = []
    writes: list[int] = []
    for node in ast.walk(fn):
        match node:
            case ast.AugAssign(
                target=ast.Name(id=name), op=ast.BitOr(), value=ast.Name(id=value)
            ) if name == target and value == source:
                if merged:
                    return False
                merged = node.lineno
            case ast.Subscript(
                value=ast.Name(id=name), slice=ast.Constant(value=item), ctx=ast.Load()
            ) if name == target and item == key:
                reads.append(node.lineno)
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) if name == target:
                writes.append(node.lineno)
    return bool(
        merged
        and max(reads, default=0) > merged
        and max(writes, default=0) == merged
        and not _modified(fn, target, allow_set=True)
    )


def _modified(fn: ast.FunctionDef, param: str, *, allow_set: bool = False) -> bool:
    for node in ast.walk(fn):
        match node:
            case ast.Subscript(value=ast.Name(id=name), ctx=ctx) if name == param and (
                isinstance(ctx, ast.Del) or (isinstance(ctx, ast.Store) and not allow_set)
            ):
                return True
            case ast.Assign(value=ast.Name(id=name)) | ast.AnnAssign(value=ast.Name(id=name)) if (
                name == param
            ):
                # A later write through the alias could remove the key.
                return True
            case ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr=method)) if (
                name == param and method not in {"items", "get", "keys", "values"}
            ):
                return True
    return False


def _uses(call: ast.Call, name: str) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == name
        for arg in [*call.args, *(kw.value for kw in call.keywords)]
        for node in (arg.value if isinstance(arg, ast.Starred) else arg,)
    )


def _passed_elsewhere(fn: ast.FunctionDef, name: str, target: ast.Call | None = None) -> bool:
    return any(
        isinstance(node, ast.Call) and node is not target and _uses(node, name)
        for node in ast.walk(fn)
    )


def _identity(fn: ast.FunctionDef) -> bool:
    # A visible transformation can discard even a key the caller normalized.
    args = (*fn.args.posonlyargs, *fn.args.args)
    match fn.body:
        case [ast.Return(value=ast.Name(id=name))]:
            return bool(args and name == args[0].arg)
    return False


def _argument(
    fn: ast.FunctionDef,
    call: ast.Call,
    dispatch: ast.FunctionDef,
    param: str,
    key: str,
    resolve: _Resolve,
) -> str:
    args = (*dispatch.args.posonlyargs, *dispatch.args.args)
    if (
        call.keywords
        or len(call.args) > len(args)
        or any(isinstance(a, ast.Starred) for a in call.args)
        or _passed_elsewhere(fn, param, call)
    ):
        return ""
    found: list[str] = []
    for arg, expr in zip(args, call.args, strict=False):
        match expr:
            case ast.Name(id=name) if name == param:
                found.append(arg.arg)
            case ast.Call(func=ast.Name(id=helper), args=[ast.Name(id=name)], keywords=[]) if (
                helper.startswith("_")
                and arg.arg == param
                and _merged(fn, param, name, key)
                and not _passed_elsewhere(fn, name, expr)
            ):
                seen, transform = resolve(helper)
                if seen and (not transform or not _identity(transform)):
                    return ""
                found.append(arg.arg)
    if (
        len(found) != 1
        or binding_counts(ast.walk(dispatch))[found[0]] != 1
        or _modified(fn, param)
        or _modified(dispatch, found[0])
    ):
        return ""
    return found[0]


def _lookup(fn: ast.FunctionDef) -> bool:
    args = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
    returns = [n.value for n in ast.walk(fn) if isinstance(n, ast.Return)]
    match returns:
        case [ast.Subscript(value=ast.Name(id=source), slice=ast.Name(id=key))]:
            counts = binding_counts(ast.walk(fn))
            return (
                args == [source, key]
                and counts[source] == counts[key] == 1
                and not _modified(fn, source)
                and not _passed_elsewhere(fn, source)
            )
    return False


def _lookup_tests(fn: ast.FunctionDef) -> dict[ast.expr, tuple[str, ast.If]]:
    # Only the next statement in the same block sees the lookup with
    # no intervening reassignment or earlier branch that can exit.
    tests = {}
    first_exit = min(
        (
            stmt.lineno
            for stmt in ast.walk(fn)
            if isinstance(
                stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue, ast.Yield, ast.YieldFrom)
            )
        ),
        default=float("inf"),
    )
    for node in ast.walk(fn):
        for field, block in ast.iter_fields(node):
            if field not in {"body", "orelse"} or not isinstance(block, list):
                continue
            for first, second in zip(block, block[1:], strict=False):
                if first.lineno >= first_exit:
                    break
                if isinstance(first, ast.Assign) and isinstance(second, ast.If):
                    if len(first.targets) == 1 and isinstance(first.targets[0], ast.Name):
                        tests[first.value] = (first.targets[0].id, second)
    return tests


def _comparisons(
    dispatch: ast.FunctionDef,
    mapping: str,
    key: str,
    resolve: _Resolve,
) -> set[tuple[str, str, ast.If]]:
    # Restrict loop keys to the loop body. A lookup can instead bind the
    # key through a helper returning mapping[key].
    keys: set[tuple[str, str, ast.If]] = set()
    counts = binding_counts(ast.walk(dispatch))
    conflicting = {
        target.id
        for assign in ast.walk(dispatch)
        if isinstance(assign, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
        and isinstance(assign.value, ast.Constant)
        and assign.value.value != key
        for target in (assign.targets if isinstance(assign, ast.Assign) else [assign.target])
        if isinstance(target, ast.Name)
    }
    tests = _lookup_tests(dispatch)
    for node in ast.walk(dispatch):
        match node:
            case ast.For(
                target=ast.Tuple(elts=[ast.Name(id=k), ast.Name(id=v)]),
                iter=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=m), attr="items"), args=[], keywords=[]
                ),
            ) if m == mapping and counts[k] == 1:
                if node is dispatch.body[0] and isinstance(node.body[0], ast.If):
                    keys.add((k, v, node.body[0]))
            case ast.Call(
                func=ast.Name(id=name), args=[ast.Name(id=m), ast.Name(id=k)], keywords=[]
            ) if (
                m == mapping
                and k not in conflicting
                and not counts[name]
                and name.startswith("_")
                and (fn := resolve(name)[1])
                and _lookup(fn)
            ):
                if node in tests:
                    variable, test = tests[node]
                    if variable != k:
                        keys.add((k, variable, test))
            case ast.Call() if _uses(node, mapping):
                # A recursive dispatcher has the same mutation checks.
                # Any other function could consume the key before the test.
                if not isinstance(node.func, ast.Name) or node.func.id != dispatch.name:
                    return set()
    return keys


def _matches(test: ast.expr, subject: str, value: str, key: str, item: ast.expr | None) -> bool:
    # Only an unchanged literal can resolve a value-type guard.
    if isinstance(test, ast.BoolOp):
        match test:
            case ast.BoolOp(
                op=ast.And(),
                values=[
                    condition,
                    ast.Call(
                        func=ast.Name(id="isinstance"),
                        args=[ast.Name(id=var), ast.Name(id=typ)],
                        keywords=[],
                    ),
                ],
            ) if (
                var == value and isinstance(item, ast.Set) and typ in {"set", "Set", "AbstractSet"}
            ):
                test = condition
            case _:
                return False
    match test:
        case ast.Compare(
            left=ast.Name(id=name), ops=[ast.Eq()], comparators=[ast.Constant(value=literal)]
        ):
            return name == subject and literal == key
    return False


def mapping_helpers(
    fn: ast.FunctionDef,
    query: str,
    call: ast.Call,
    dispatch: ast.FunctionDef,
    resolve: _Resolve,
) -> set[str]:
    arg = _input(fn, query)
    if not arg or not (mapping := _argument(fn, call, dispatch, arg[0], arg[1], resolve)):
        return set()
    keys = _comparisons(dispatch, mapping, arg[1], resolve)
    # Normalization can keep the key but change the value's type.
    item = arg[2] if _uses(call, arg[0]) else None
    names: set[str] = set()
    for key, value, node in keys:
        if not _matches(node.test, key, value, arg[1], item):
            continue
        # A nested branch can rule out the call for the given value.
        first = node.body[0]
        if not isinstance(first, (ast.Expr, ast.Return)) or not isinstance(first.value, ast.Call):
            continue
        for child in ast.walk(first):
            if isinstance(child, (ast.IfExp, ast.BoolOp, ast.comprehension)):
                return set()
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id.startswith("_")
            ):
                names.add(child.func.id)
    return names
