"""Find the registered implementation of a call in an embedded expression."""

from __future__ import annotations

import ast
import re

from server.code.app.search.priors import asks_for_implementation, is_generated_file
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.receiver_methods import _calls, _outline_source
from server.code.app.search.related_methods import _eligible, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit

# An inline expression or the first literal argument to the named package.
_INLINE = re.compile(r"(?<!\x60)\x60([a-z]\w*)\([^()\x60]*\)\x60(?!\x60)")


def _call(query: str, package: str) -> str:
    entry = rf"(?<![\w.]){re.escape(package)}\.[a-z]\w*"
    # Count candidates before parsing. A nested call or an indexed
    # result can be the real question even if the setup looks simpler.
    if not re.search(entry + r"\b", query) or len(re.findall(r"(?<![\w.])\w+\s*\(", query)) != 1:
        return ""
    calls = re.findall(r"\.\s*\w+\s*\(", query)
    if not calls:
        # A standalone expression in the setup may be unrelated to the
        # question. Require the user to ask about the expression itself.
        requests = [s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?")]
        match = _INLINE.search(" ".join(requests))
        return match[1] if match else ""
    if len(calls) != 1:
        return ""
    # The only dotted call must enclose the literal, regardless of the
    # spelling of another method or how deeply its arguments are nested.
    literal = re.search(entry + r"""\(\s*(['"])([a-z]\w*)\([^()'"]*\)\1\s*[,)]""", query)
    return literal[2] if literal else ""


def _package(unit: CodeUnit) -> str:
    return unit.symbol.partition("::")[0].removeprefix("src.").partition(".")[0]


def _method(unit: CodeUnit) -> ast.FunctionDef | None:
    if unit.kind != "function" or not (source := source_lines(unit)):
        return None
    fn = python_function("".join(source))
    if (
        not isinstance(fn, ast.FunctionDef)
        or not fn.col_offset
        or fn.name != bare_name(unit.symbol)
    ):
        return None
    return fn


def _registered(loop: ast.For, receiver: str, prefix: str, tags: set[str], table: str) -> bool:
    """Match a prefix guard and the same name sliced to form a dispatch key."""
    match loop:
        case ast.For(
            target=ast.Tuple(elts=[ast.Name(id=name), ast.Name(id=method)]),
            iter=ast.Call(args=[ast.Name(id=owner), *_]),
            body=[ast.If(test=test, body=[ast.Continue()], orelse=[]), *rest],
            orelse=[],
        ) if owner == receiver:
            pass
        case _:
            return False
    match test:
        case ast.UnaryOp(
            op=ast.Not(),
            operand=ast.Call(
                func=ast.Attribute(value=ast.Name(id=key), attr="startswith"),
                args=[ast.Constant(value=value)],
                keywords=[],
            ),
        ) if key == name and value == prefix:
            pass
        case _:
            return False
    # A registry can restrict membership to functions marked by a decorator.
    match rest:
        case [
            ast.Assign(
                targets=[ast.Name(id=var)],
                value=ast.Call(
                    func=ast.Name(id="getattr"),
                    args=[ast.Name(id=item), ast.Constant(value=tag), ast.Constant(value=None)],
                ),
            ),
            ast.If(
                test=ast.Compare(
                    left=ast.Name(id=label),
                    ops=[ast.IsNot()],
                    comparators=[ast.Constant(value=None)],
                ),
                body=body,
                orelse=[],
            ),
        ] if item == method and label == var and tag in tags:
            rest = body
    match rest:
        case [
            ast.Assign(
                targets=[
                    ast.Subscript(
                        value=ast.Name(id=dest),
                        slice=ast.Subscript(
                            value=ast.Name(id=raw),
                            slice=ast.Slice(
                                lower=ast.Constant(value=offset), upper=None, step=None
                            ),
                        ),
                    )
                ],
                value=stored,
            )
        ] if dest == table and raw == name and type(offset) is int and offset == len(prefix):
            values = stored.values if isinstance(stored, ast.Dict) else [stored]
            return any(isinstance(v, ast.Name) and v.id == method for v in values)
        case _:
            return False


def _builds_table(unit: CodeUnit, prefix: str, tags: set[str]) -> bool:
    fn = _method(unit)
    if not fn or fn.decorator_list or len(fn.args.args) != 1:
        return False
    receiver = fn.args.args[0].arg
    match fn.body:
        case [
            ast.Assign(targets=[ast.Name(id=table)], value=ast.Dict(keys=[])),
            ast.For() as loop,
            ast.Assign(
                targets=[ast.Attribute(value=ast.Name(id=owner))], value=ast.Name(id=result)
            ),
        ] if result == table and owner == receiver:
            return _registered(loop, receiver, prefix, tags, table)
        case _:
            return False


def _owner(outline: CodeUnit, fn: ast.FunctionDef, name: str) -> str:
    if outline.kind != "class_skeleton" or outline.elided or outline.granularity != "unit":
        return ""
    source = _outline_source(outline)
    header = re.match(rf"class {re.escape(name)}\(\s*metaclass\s*=\s*(\w+)\s*\)\s*:", source)
    if not header or len(re.findall(rf"(?m)^[ \t]+def {re.escape(fn.name)}\(", source)) != 1:
        return ""
    return header[1]


def _select(
    ranked: list[CodeUnit], hidden: list[CodeUnit], package: str, name: str
) -> tuple[int, ...]:
    suffix = "_" + name
    candidates = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.kind == "function"
        and u.symbol.endswith(suffix)
        and u.symbol.count("::") == 2
        and _package(u) == package
        and u.via == "both"
        and production_source(u, methods=True)
    ]
    if len(candidates) != 1:
        return ()
    index = candidates[0]
    hit = ranked[index]
    fn = _method(hit)
    if not fn or is_generated_file(hit.path):
        return ()
    prefix = fn.name.removesuffix(name)
    scope, _, _ = hit.symbol.rpartition("::")
    module, _, owner = scope.rpartition("::")
    outlines = [u for u in ranked if u.symbol == scope and u.path == hit.path]
    if len(outlines) != 1 or not (meta := _owner(outlines[0], fn, owner)):
        return ()
    outline = outlines[0]
    if not outline.start_line < hit.start_line <= hit.end_line <= outline.end_line:
        return ()
    for u in [*ranked, *hidden]:
        symbol = unnumbered(u.symbol)
        if (
            u.kind == "function"
            and u is not hit
            and (bare_name(symbol) == name or (_package(u) == package and symbol.endswith(suffix)))
            and production_source(u, methods=True)
        ):
            return ()
        if (u is not hit and symbol == hit.symbol) or (u is not outline and symbol == scope):
            return ()
    tags = {
        d.func.id
        for d in fn.decorator_list
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Name)
    }
    builders = [
        i
        for i, u in enumerate(ranked)
        if u.path == hit.path
        and u.symbol.rpartition("::")[0] == f"{module}::{meta}"
        and "startswith" in u.body
        and prefix in u.body
    ]
    if (
        len(builders) != 1
        or builders[0] >= _POOL_KEEP
        or not _builds_table(ranked[builders[0]], prefix, tags)
    ):
        return ()
    # A method can return a closure that performs the operation later.
    calls = _calls(fn)
    helpers = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path == hit.path
        and u.symbol.rpartition("::")[0] == scope
        and bare_name(u.symbol) in calls
    ]
    if len(helpers) > 2 or any(not _method(ranked[i]) for i in helpers):
        return ()
    selected = (index, *helpers, *builders)
    symbols = {ranked[i].symbol for i in selected}
    if len(symbols) != len(selected) or sum(
        unnumbered(u.symbol) in symbols for u in [*ranked, *hidden]
    ) != len(selected):
        return ()
    return selected


def place_python_registry(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> list[CodeUnit]:
    """Show the method and the evidence for its public name beside the entry point."""
    if not ranked or not ranked[0].path.endswith(".py") or "(" not in query or len(query) > 2048:
        return ranked
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    query = " ".join(query.split())
    package = _package(ranked[0])
    budget = st.result.budget
    if (
        not package.isidentifier()
        or not production_source(ranked[0], methods=True)
        or not query.endswith("?")
        or not (name := _call(query, package))
        or not _eligible(st, ranked, query)
        or len(hidden) > len(ranked)
        or any(u.namespace for u in hidden)
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or (budget is not None and not budget.left_ms())
        or not (selected := _select(ranked, hidden, package, name))
        or (budget is not None and not budget.left_ms())
    ):
        return ranked
    # Keep the package entry point and any competing matches pinned,
    # including names below the page that a cursor may still request.
    mentioned = set(re.findall(r"\b\w+\b", query))
    # A comparison can name a second public operation without calling
    # it. The raw identifier in the index still has the registry prefix.
    method = ranked[selected[0]].symbol
    prefix = method.removesuffix(name)
    competing = tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if (other := unnumbered(u.symbol)) != method
        and other.startswith(prefix)
        and other.removeprefix(prefix) in mentioned
    )
    # A competing operation on the first page could lose its body.
    # Never lift a call in the setup past a better ranked alternative.
    if competing and competing[0] < max(_FIRST_PAGE, selected[0]):
        return ranked
    entries = set(re.findall(rf"(?<![\w.]){re.escape(package)}\.([a-z]\w*)", query))
    reserved = tuple(
        i for i, u in enumerate(ranked[:_POOL_KEEP]) if bare_name(unnumbered(u.symbol)) in mentioned
    )
    roots = [
        i
        for i in reserved
        if i < _FIRST_PAGE
        and bare_name(ranked[i].symbol) in entries
        and _package(ranked[i]) == package
    ]
    chosen = tuple(dict.fromkeys((0, *roots, *selected)))
    if not group_subject(query, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in chosen)):
        return ranked
    return _place(st, ranked, query, hidden, chosen, reserved=(*reserved, *competing))
