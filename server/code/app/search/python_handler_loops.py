"""Recognize repeated dispatch through a table supplied to a Python factory."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable

from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.python_handler_tables import _Factory


def _alias_resolver(
    nodes: list[ast.AST], counts: Counter[str]
) -> Callable[[ast.expr], ast.expr | None]:
    aliases = {
        name.id: node.value
        for node in nodes
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None
        for name in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(name, ast.Name)
    }

    def resolve(value: ast.expr) -> ast.expr | None:
        while isinstance(value, ast.Name) and value.id in aliases:
            source = aliases[value.id]
            if counts[value.id] != 1 or (source.lineno, source.col_offset) >= (
                value.lineno,
                value.col_offset,
            ):
                return None
            value = source
        return value

    return resolve


def _handler_slots(value: ast.expr, receiver: str, field: str) -> set[int]:
    if isinstance(value, ast.IfExp) and isinstance(value.body, ast.List) and not value.body.elts:
        value = value.orelse
    if not isinstance(value, ast.ListComp) or not isinstance(value.elt, ast.Tuple):
        return set()
    slots = set()
    for i, part in enumerate(value.elt.elts):
        match part:
            case ast.Subscript(
                value=ast.Attribute(value=ast.Name(id=owner), attr=name), slice=ast.Name()
            ) if owner == receiver and name == field:
                slots.add(i)
    return slots


def _collected(
    nodes: list[ast.AST], source: ast.Name, receiver: str, field: str, bindings: int
) -> set[int]:
    """Every assignment must read the same table or the cache filled from that table."""
    reads = {source}
    caches: set[str] = set()
    loaded: set[str] = set()
    slots: set[int] | None = None
    for node in nodes:
        match node:
            case ast.Compare(
                left=ast.Name() as name, ops=[ast.Is()], comparators=[ast.Constant(value=None)]
            ):
                reads.add(name)
            case ast.Assign(targets=targets, value=value) if any(
                isinstance(t, ast.Name) and t.id == source.id for t in targets
            ):
                bindings -= 1
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id == receiver
                ):
                    loaded.add(value.attr)
                    continue
                indices = _handler_slots(value, receiver, field)
                if not indices:
                    return set()
                slots = indices if slots is None else slots & indices
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == receiver
                    ):
                        caches.add(target.attr)
    if (
        bindings
        or not loaded <= caches
        or any(
            isinstance(n, ast.Name)
            and n.id == source.id
            and isinstance(n.ctx, ast.Load)
            and n not in reads
            for n in nodes
        )
    ):
        return set()
    return slots or set()


def _iterates_handlers(fn: ast.FunctionDef, nodes: list[ast.AST], field: str) -> bool:
    """A factory can collect indexed handlers and pass the job to each one in a loop."""
    receiver = (fn.args.posonlyargs + fn.args.args)[0].arg
    counts = binding_counts(nodes)
    for loop in nodes:
        if not (
            isinstance(loop, ast.For)
            and isinstance(loop.iter, ast.Name)
            and isinstance(loop.target, ast.Tuple)
            and (slots := _collected(nodes, loop.iter, receiver, field, counts[loop.iter.id]))
        ):
            continue
        handlers = {
            item.id
            for i, item in enumerate(loop.target.elts)
            if i in slots and isinstance(item, ast.Name) and counts[item.id] == 1
        }
        for child in ast.walk(loop):
            match child:
                case ast.Call(func=ast.Name(id=callee), args=[ast.Name(id=arg), *_]) if (
                    callee in handlers and arg == receiver
                ):
                    return True
    return False


def _table_loop(fn: ast.FunctionDef, field: str) -> bool:
    """Look for a second dispatch loop over the factory table."""
    nodes = list(ast.walk(fn))
    args = fn.args.posonlyargs + fn.args.args
    if not args or not any(isinstance(n, ast.For) for n in nodes):
        return False
    receiver = args[0].arg
    counts = binding_counts(nodes)
    assignments: Counter[str] = Counter()
    aliases = set()
    for node in nodes:
        match node:
            case ast.Assign(
                targets=[ast.Name(id=name)],
                value=ast.Attribute(value=ast.Name(id=owner), attr=attr),
            ) if attr == field:
                assignments[name] += 1
                if owner == receiver:
                    aliases.add(name)
    for loop in nodes:
        if not isinstance(loop, ast.For):
            continue
        keys = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)}
        calls = set()
        for child in ast.walk(loop):
            match child:
                case ast.Assign(
                    targets=[ast.Name(id=handler)],
                    value=ast.Subscript(value=ast.Name(id=alias), slice=ast.Name(id=key)),
                ) if (
                    alias in aliases
                    and counts[alias] == assignments[alias]
                    and key in keys
                    and counts[handler] == 1
                ):
                    calls.add(handler)
        if any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in calls
            for n in ast.walk(loop)
        ):
            return True
    return False


def _nested_values(nodes: list[ast.AST], value: str) -> set[str]:
    parts = {value}
    for node in nodes:
        match node:
            case ast.For(iter=ast.Name(id=name), target=ast.Name(id=part)) if name == value:
                parts.add(part)
            case ast.For(
                iter=ast.Call(func=ast.Name(id="enumerate"), args=[ast.Name(id=name)]),
                target=ast.Tuple(elts=[_, ast.Name(id=part)]),
            ) if name == value:
                parts.add(part)
    return parts


def _calls_entry(fn: ast.FunctionDef, entry: str) -> bool:
    params = fn.args.posonlyargs + fn.args.args
    return bool(params) and any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == entry
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == params[0].arg
        for n in ast.walk(fn)
    )


def _constructs_copy(fn: ast.FunctionDef) -> bool:
    params = fn.args.posonlyargs + fn.args.args
    nodes = list(ast.walk(fn))
    resolve = _alias_resolver(nodes, binding_counts(nodes))
    for node in nodes:
        if not isinstance(node, ast.Return) or not isinstance(node.value, ast.Call) or not params:
            continue
        ctor = resolve(node.value.func)
        if ctor and any(
            isinstance(n, ast.Attribute)
            and n.attr == "__class__"
            and isinstance(n.value, ast.Name)
            and n.value.id == params[0].arg
            for n in ast.walk(ctor)
        ):
            return True
    return False


def _recursive_factory(
    factory: _Factory,
    entry: str,
    handlers: list[ast.FunctionDef | ast.AsyncFunctionDef | None],
    protected: set[str],
) -> bool | None:
    """None means no re-entry. A second table loop alone cannot establish a callback receiver."""
    if (
        not factory.class_field
        or len(handlers) != 1
        or not isinstance(handler := handlers[0], ast.FunctionDef)
    ):
        return None
    args = handler.args.posonlyargs + handler.args.args
    if len(args) < 2:
        return None
    receiver, value = args[0].arg, args[1].arg
    nodes = list(ast.walk(handler))
    # The outer function name is bound in the module. Its input can
    # legitimately use the same name inside the function.
    bindings = binding_counts(nodes[1:])
    if bindings[receiver] != 1 or bindings[value] != 1:
        return None
    parts = _nested_values(nodes, value)
    resolve = _alias_resolver(nodes, bindings)
    methods = [m for m in factory.nodes if isinstance(m, ast.FunctionDef)]
    for node in nodes:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = resolve(node.func.value)
        matches = [m for m in methods if m.name == node.func.attr]
        if len(matches) != 1:
            continue
        if isinstance(owner, ast.Name) and owner.id == receiver:
            if any(isinstance(a, ast.Name) and a.id in parts for a in node.args) and _table_loop(
                matches[0], factory.field
            ):
                protected.add(node.func.attr)
                return False
        # The handler may copy the job with a nested input and invoke a
        # method on that copy which calls the original entry again.
        elif (
            isinstance(owner, ast.Call)
            and isinstance(owner.func, ast.Attribute)
            and isinstance(owner.func.value, ast.Name)
            and owner.func.value.id == receiver
            and any(isinstance(k.value, ast.Name) and k.value.id == value for k in owner.keywords)
            and any(m.name == owner.func.attr and _constructs_copy(m) for m in methods)
            and _calls_entry(matches[0], entry)
        ):
            protected.update((owner.func.attr, node.func.attr))
            return True
    return None
