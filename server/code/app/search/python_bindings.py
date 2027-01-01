"""Check whether a Python function can replace a name used as evidence."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable

from server.code.domain.extract import py_member_reads


def binding_counts(nodes: Iterable[ast.AST]) -> Counter[str]:
    """Count possible rebindings, including local captures and comprehension targets."""
    counts: Counter[str] = Counter()
    for node in nodes:
        match node:
            case ast.Name(id=bound, ctx=ast.Store() | ast.Del()):
                counts[bound] += 1
            case ast.arg(arg=arg):
                counts[arg] += 1
            case ast.TypeVar() | ast.ParamSpec() | ast.TypeVarTuple():
                counts[node.name] += 1
            case ast.alias():
                counts[node.asname or node.name.partition(".")[0]] += 1
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                counts[node.name] += 1
            case ast.ExceptHandler() | ast.MatchAs() | ast.MatchStar() if node.name:
                counts[node.name] += 1
            case ast.MatchMapping(rest=rest) if rest:
                counts[rest] += 1
    return counts


def identity_check(fn: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    """Ignore comments, prose and checks inside a different function."""
    if binding_counts(ast.walk(fn))[name]:
        return False
    nodes = py_member_reads._binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    return any(
        isinstance(n, ast.Compare)
        and len(n.ops) == 1
        and isinstance(n.ops[0], ast.Is | ast.IsNot)
        and any(isinstance(side, ast.Name) and side.id == name for side in (n.left, *n.comparators))
        for n in nodes
    )


def writes_attribute(nodes: Iterable[ast.AST], names: set[str], *, dynamic: bool = True) -> bool:
    """Detect explicit writes and, when required, setters with computed names."""
    for node in nodes:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and node.attr in names
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, (ast.Name, ast.Attribute))
            and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr)
            in ("setattr", "delattr")
            and len(node.args) >= 2
            and (node.args[1].value in names if isinstance(node.args[1], ast.Constant) else dynamic)
        ):
            return True
    return False
