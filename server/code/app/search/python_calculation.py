"""Find one value-producing call in a leading Python method."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import unnumbered
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit

_CALL = re.compile(r"(?<![\w.])(\w+)\.(\w+)\s*\(")
# not a setting: a bound on the source one query reads of a calling method, in characters,
# the same on every deployment
CALLER_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class Calculation:
    site: tuple[str, int, str]
    subject: str
    after: int


def _subject(query: str, calls: list[tuple[str, str]]) -> str:
    # The operation in "I have an object and call x.f()" is an input.
    owner, name = calls[0]
    target = re.escape(f"{owner}.{name}")
    query = re.sub(
        r"\b((?:I|we) (?:have|create|make|use) [^.!?;]{1,96}? and) "
        rf"(?:call|invoke) (?={target}\s*\()",
        r"\1 run ",
        query,
        flags=re.I,
    )
    if len(calls) == 2:
        # A count during this call asks about execution of the given input.
        other = re.escape(f"{owner}.{calls[1][1]}")
        query = re.sub(
            rf"\b(how many times does (?:this call|it)) (?:call|invoke) (?={other}\s*\()",
            r"\1 run ",
            query,
            flags=re.I,
        )
    return query


def _receiver(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _same_index(target: ast.Subscript, key: str, expr: ast.expr, nodes: list[ast.AST]) -> bool:
    if not isinstance(target.slice, ast.Name):
        return isinstance(target.slice, ast.Constant)
    index = target.slice.id
    if binding_counts(n for n in nodes if target.lineno <= getattr(n, "lineno", 0) < expr.lineno)[
        index
    ]:
        return False
    if not binding_counts(ast.walk(expr))[index]:
        return True
    # A comprehension can revisit each key, but it must be the same mapping.
    for part in ast.walk(expr):
        if not isinstance(part, ast.comprehension) or not isinstance(part.target, ast.Name):
            continue
        match part.iter:
            case ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr="keys")):
                if name == key and part.target.id == index:
                    return binding_counts(ast.walk(expr))[index] == 1
    return False


def _direct_sequence(key: str, nodes: list[ast.AST]) -> bool:
    # Iterating a mapping exposes keys. Only a known sequence exposes the
    # value of an updated entry through a direct join.
    for node in nodes:
        match node:
            case ast.Assign(targets=[ast.Name(id=name)], value=value) if name == key:
                return isinstance(value, ast.List | ast.ListComp)
    return False


def _next_statement(target: ast.expr, parents: dict[ast.AST, ast.AST]) -> ast.stmt | None:
    # Follow only adjacent statements. The final write in an if arm or
    # loop can feed the statement after it, never one in the other arm.
    statement = parents[target]
    while isinstance(block := parents.get(statement), ast.FunctionDef | ast.If | ast.For):
        if not isinstance(statement, ast.stmt) or statement not in block.body:
            return None
        pos = block.body.index(statement) + 1
        if pos < len(block.body):
            return block.body[pos]
        if isinstance(block, ast.For) and block.orelse:
            return None
        statement = block
    return None


def _consumes(target: ast.expr, key: str, expr: ast.expr, nodes: list[ast.AST]) -> bool:
    """An assignment to one field cannot explain a read of a different field."""
    if expr.lineno <= target.lineno:
        return False
    if isinstance(target, ast.Name):
        # A binding count misses mutations and escapes through an alias.
        # Require the first use to be the result or a direct read from it.
        read = expr.value if isinstance(expr, ast.Subscript | ast.Attribute) else expr
        return (
            isinstance(read, ast.Name)
            and read.id == key
            and isinstance(read.ctx, ast.Load)
            and not any(
                isinstance(n, ast.Name)
                and n.id == key
                and n is not target
                and n is not read
                and target.lineno <= n.lineno <= (expr.end_lineno or expr.lineno)
                for n in nodes
            )
        )
    if not isinstance(target, ast.Subscript) or not _same_index(target, key, expr, nodes):
        return False
    # Passing the container to another call or storing a reference to it
    # can invalidate the write without a second assignment to this name.
    uses = {n.value for n in nodes if isinstance(n, ast.Subscript | ast.Attribute)}
    uses.update(n.test for n in nodes if isinstance(n, ast.If))
    for n in nodes:
        if (
            isinstance(n, ast.Name)
            and n.id == key
            and isinstance(n.ctx, ast.Load)
            and n.lineno != target.lineno
            and n.lineno <= (expr.end_lineno or expr.lineno)
            and n not in uses
            and n is not expr
            and not (isinstance(expr, ast.Call) and n in expr.args)
        ):
            return False
        if not isinstance(n, ast.Subscript | ast.Attribute) or not target.lineno <= n.lineno <= (
            expr.end_lineno or expr.lineno
        ):
            continue
        if not isinstance(n.value, ast.Name) or n.value.id != key:
            continue
        if isinstance(n, ast.Attribute):
            if not isinstance(n.ctx, ast.Load) or n.attr not in {"keys", "items", "values", "get"}:
                return False
            continue
        if n is target or isinstance(n.ctx, ast.Load):
            continue
        # A write in the other arm of the same conditional cannot overwrite this one.
        if not any(
            isinstance(test, ast.If)
            and test.orelse
            and test.lineno
            <= target.lineno
            < test.orelse[0].lineno
            <= n.lineno
            <= (test.end_lineno or 0)
            for test in nodes
        ):
            return False
    if isinstance(expr, ast.Name):
        return expr.id == key
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "join"
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Name)
    ):
        return expr.args[0].id == key and _direct_sequence(key, nodes)
    return any(
        isinstance(n, ast.Subscript)
        and isinstance(n.value, ast.Name)
        and n.value.id == key
        and isinstance(n.slice, ast.Name | ast.Constant)
        and ast.dump(n.slice) == ast.dump(target.slice)
        for n in ast.walk(expr)
    )


def _result(fn: ast.FunctionDef) -> ast.Attribute | None:
    # A call that only logs or refreshes the result need not compute the value.
    produced: set[ast.expr] = set()
    assignments = []
    nodes = list(ast.walk(fn))
    bindings = binding_counts(nodes)
    if bindings["self"] != 1:
        return None
    fields = set()
    for node in nodes:
        if (
            namespace_access(node)
            or isinstance(
                node, (ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda, ast.Yield, ast.YieldFrom)
            )
            or isinstance(node, ast.FunctionDef)
            and node is not fn
        ):
            return None
        if (
            isinstance(node, ast.Attribute)
            and _receiver(node)
            and isinstance(node.ctx, ast.Store | ast.Del)
        ):
            if node.attr in fields:
                return None
            fields.add(node.attr)
        if isinstance(node, ast.Return) and node.value:
            produced.add(node.value)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if _receiver(target):
                produced.add(node.value)
            else:
                assignments.append((target, node.value))
    # One intermediate value may be read through an expression or a container.
    parents = {child: n for n in nodes for child in ast.iter_child_nodes(n)}
    results = {parents[expr]: expr for expr in produced}
    for target, value in assignments:
        key = target.value if isinstance(target, ast.Subscript) else target
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and _receiver(value.func)
            and isinstance(key, ast.Name)
            and key.id != "self"
            and bindings[key.id] == 1
            and (next_stmt := _next_statement(target, parents)) is not None
            and (result := results.get(next_stmt)) is not None
            and _consumes(target, key.id, result, nodes)
        ):
            produced.add(value)
    methods = [
        expr.func
        for expr in produced
        if isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and _receiver(expr.func)
    ]
    if len(methods) != 1:
        return None
    call = methods[0]
    if call.attr == fn.name or call.attr.startswith("__") or writes_attribute(nodes, {call.attr}):
        return None
    return call


def calculation_site(st: _SearchState, ranked: list[CodeUnit], query: str) -> Calculation | None:
    """Only consider a leading method on the class specified in the question."""
    if (
        not ranked
        or not ranked[0].path.endswith(".py")
        or len(query) > 2048
        or not query.endswith("?")
        or st.definition_rows
        or "called_helpers_ms" in st.work
        or len(st.ranked_symbols.get(ranked[0].unit_id, ())) != 1
    ):
        return None
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject
    from server.code.app.search.related_methods import _eligible

    root = ranked[0]
    scope, _, name = root.symbol.rpartition("::")
    owner = scope.rpartition("::")[-1]
    if (
        root.kind != "function"
        or scope.count("::") != 1
        or not owner.isidentifier()
        or not name.isidentifier()
        or len(root.body) > CALLER_LIMIT
        or not re.search(rf"\b{re.escape(owner)}\b", query)
        or not production_source(root, methods=True)
        or not _eligible(st, ranked, query)
        or not asks_for_behavior_source(query)
    ):
        return None
    calls = _CALL.findall(query)
    if (
        not 1 <= len(calls) <= 2
        or len(calls) != query.count("(")
        or calls[0][1] != name
        or len({receiver for receiver, _ in calls}) != 1
    ):
        return None
    receiver = calls[0][0]
    if receiver != owner and not re.search(
        rf"\b{re.escape(owner)}\s+{re.escape(receiver)}\b", query
    ):
        return None
    fn = python_function("".join(source_lines(root)))
    if not isinstance(fn, ast.FunctionDef) or fn.name != name or fn.decorator_list:
        return None
    args = fn.args.posonlyargs or fn.args.args
    if not args or args[0].arg != "self" or not (call := _result(fn)):
        return None
    if any(
        unnumbered(u.symbol).endswith(f"::{owner}::{name}")
        or unnumbered(u.symbol) == f"{scope}::{call.attr}"
        for u in ranked[1:]
    ):
        return None
    # Preserve the second requested operation if it is already on the first page.
    subjects = [root.unit_id]
    after = 0
    if len(calls) == 2:
        other = calls[1][1]
        targets = [
            i
            for i, u in enumerate(ranked[1 : _FIRST_PAGE - 1], 1)
            if u.symbol == f"{scope}::{other}" and u.path == root.path
        ]
        if len(targets) != 1 or not any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and _receiver(n.func)
            and n.func.attr == other
            for n in ast.walk(fn)
        ):
            return None
        after = targets[0]
        subjects.append(ranked[after].unit_id)
    subject = _subject(query, calls)
    if not group_subject(subject, ranked[:_FIRST_PAGE], tuple(subjects)):
        return None
    site = root.symbol, root.start_line + call.lineno - 1, call.attr
    return Calculation(site, subject, after)
