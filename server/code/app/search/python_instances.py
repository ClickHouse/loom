"""Resolve an inline Python example before file diversity separates a class from its methods."""

from __future__ import annotations

import ast
import re

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.python_context_manager import _arguments
from server.code.app.search.python_operations import _methods, _names_owner
from server.code.app.search.ranked_python import production_source
from server.code.app.search.receiver_methods import (
    _consistent_outlines,
    _method,
    _outline_source,
    _unchanged,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL
from server.code.domain.units import CodeUnit

_STANDARD_BASE = r"(?:object|(?:dict|list|set)(?:\[[\w., \[\]]+\])?)"


def _example(query: str, owner: str) -> tuple[str, list[ast.Call]] | None:
    """Read only inline code. Require one unambiguous operation on constructed values."""
    from server.code.app.search.function_question import asks_for_behavior_source

    parts = query.split("`")
    if len(parts) % 2 == 0 or not 3 <= len(parts) <= 17 or not query.endswith("?"):
        return None
    prose = "value".join(parts[::2])
    # Whitespace has been normalized. A comment can hide a later write
    # that originally began on a new line.
    if (
        not asks_for_implementation(prose)
        or any("#" in part for part in parts[1::2])
        or re.search(r"""[='"]\s*`|`\s*['"]|\b(?:setattr|delattr)\b""", query)
        or not (
            asks_for_behavior_source(prose)
            or re.search(r"\b(?:what is value|does value evaluate to)\b", prose, re.I)
        )
    ):
        return None
    try:
        tree = ast.parse("\n".join(part.strip() for part in parts[1::2]))
    except (SyntaxError, ValueError, RecursionError):
        return None
    bindings = binding_counts(ast.walk(tree))
    if bindings[owner] or re.search(rf"\b{owner}\b", prose):
        return None
    instances: set[str] = set()
    calls: list[ast.Call] = []
    names: set[str] = set()
    separate: set[str] = set()
    for stmt in tree.body:
        match stmt:
            case ast.Assign(targets=[ast.Name(id=target)], value=value):
                if bindings[target] != 1:
                    return None
            case ast.Expr(value=value):
                target = ""
            case _:
                return None
        # Only the receiver and its constructor may be calls in this expression.
        nested = [n for n in ast.walk(value) if isinstance(n, ast.Call)]
        if not nested:
            # A standalone name can be the target of a replacement described
            # in the surrounding prose, outside the code span.
            for node in ast.walk(value):
                if isinstance(node, ast.Name):
                    separate.add(node.id)
                elif isinstance(node, ast.Attribute):
                    separate.add(node.attr)
            continue
        if isinstance(value, ast.Compare):
            value = value.left
        if not isinstance(value, ast.Call):
            return None
        if _new(value, owner) and target and len(nested) == 1:
            instances.add(target)
            continue
        if not isinstance(value.func, ast.Attribute):
            return None
        obj = value.func.value
        local = isinstance(obj, ast.Name) and obj.id in instances
        if not (local or _new(obj, owner)) or len(nested) != (1 if local else 2):
            return None
        names.add(value.func.attr)
        calls.append(value)
    if (
        len(names) != 1
        or separate & (names | instances | {owner})
        or any(re.search(rf"\b{name}\b", prose) for name in instances)
    ):
        return None
    return names.pop(), calls


def _new(value: ast.expr, owner: str) -> bool:
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == owner
        and not value.args
        and not value.keywords
    )


def _initializer(
    ranked: list[CodeUnit], scope: str, call: ast.Call
) -> tuple[int, ast.FunctionDef, str] | None:
    outlines = [u for u in ranked if u.path == ranked[0].path and u.symbol == scope]
    index = _methods(ranked, scope).get("__init__")
    if (
        len(outlines) != 1
        or index is None
        or not isinstance(fn := _method(ranked[index]), ast.FunctionDef)
    ):
        return None
    header = _outline_source(outlines[0]).partition("\n")[0]
    name = scope.rpartition("::")[2]
    match = re.fullmatch(rf"class {name}(?:\((\w+)?\))?:\s*", header)
    if not match or _arguments(fn, call, bound=True) is None:
        return None
    return index, fn, match[1] or ""


def _returned(fn: ast.FunctionDef, call: ast.Call) -> bool:
    """Follow a direct return or the immediately preceding cache write."""
    if not fn.body or not isinstance(final := fn.body[-1], ast.Return):
        return False
    if final.value is call:
        return True
    if len(fn.body) < 2:
        return False
    step = fn.body[-2]
    if isinstance(step, ast.If) and len(step.body) == 1 and not step.orelse:
        step = step.body[0]
    if not isinstance(step, ast.Assign) or step.value is not call or len(step.targets) != 1:
        return False
    match step.targets[0], final.value:
        case ast.Name(id=local), ast.Name(id=result):
            return local == result
        case (
            ast.Subscript(value=ast.Name(id="self"), slice=ast.Name(id=key)),
            ast.Subscript(value=ast.Name(id="self"), slice=ast.Name(id=index)),
        ):
            return key == index
        case _:
            return False


def _constructed_result(
    ranked: list[CodeUnit], module: str, fn: ast.FunctionDef
) -> tuple[int, ...]:
    # A return annotation alone does not identify a constructor call.
    if not isinstance(fn.returns, ast.Name):
        return ()
    name = fn.returns.id
    if binding_counts(ast.walk(fn))[name]:
        return ()
    calls = [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
    ]
    if (
        len(calls) != 1
        or not _returned(fn, calls[0])
        or not (init := _initializer(ranked, f"{module}::{name}", calls[0]))
    ):
        return ()
    index, initializer, base = init
    if base in ("", "object"):
        return (index,)
    if base == name or binding_counts(ast.walk(initializer))["super"]:
        return ()
    delegated = [
        n
        for n in ast.walk(initializer)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "__init__"
        and _new(n.func.value, "super")
    ]
    if len(delegated) != 1 or not (
        parent := _initializer(ranked, f"{module}::{base}", delegated[0])
    ):
        return ()
    return (index, parent[0]) if parent[2] in ("", "object") else ()


def select_instance(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit], resolved: str
) -> tuple[int, ...]:
    """Bind the example to one resolved class and prefer the explicit method."""
    if (
        len(query) > MAX_BODY_CHARS
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
    ):
        return ()
    unit = next((u for u in ranked[:_FIRST_PAGE] if u.unit_id == resolved), None)
    if (
        not unit
        or unit.kind != "class_skeleton"
        or unit.path != ranked[0].path
        or not production_source(unit)
        or len(unit.body) > MAX_BODY_CHARS
        or sum(u.symbol == unit.symbol and u.path == unit.path for u in ranked) != 1
    ):
        return ()
    module, _, owner = unit.symbol.partition("::")
    if (
        owner + "()" not in query
        or not re.fullmatch(
            rf"class {owner}(?:\((?:{_STANDARD_BASE})?\))?:\s*",
            _outline_source(unit).partition("\n")[0],
        )
        or not (example := _example(query, owner))
        or not _names_owner(ranked, hidden, module, owner, query)
    ):
        return ()
    name, calls = example
    methods = _methods(ranked, unit.symbol)
    i = methods.get(name)
    if (
        i is None
        or not isinstance(fn := _method(ranked[i]), ast.FunctionDef)
        or any(_arguments(fn, call, bound=True) is None for call in calls)
        or not _unchanged(ranked, {n: [j] for n, j in methods.items()}, [fn], hidden)
    ):
        return ()
    selected: tuple[int, ...] = (i,)
    if "__init__" in methods:
        init = _method(ranked[methods["__init__"]])
        empty = ast.Call(func=ast.Name(id=owner, ctx=ast.Load()), args=[], keywords=[])
        if not isinstance(init, ast.FunctionDef) or _arguments(init, empty, bound=True) is None:
            return ()
        selected += (methods["__init__"],)
    elif following := _constructed_result(ranked, module, fn):
        indices = (i, *following)
        scopes = {ranked[j].symbol.rpartition("::")[0] for j in indices}
        if _consistent_outlines(ranked + hidden, hidden, scopes, list(indices)):
            return indices
    return (
        selected
        if _consistent_outlines(ranked + hidden, hidden, {unit.symbol}, list(selected))
        else ()
    )
