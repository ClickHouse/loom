"""Keep a decorator's enabled callback with the fields its class declares."""

from __future__ import annotations

import ast
import re

from server.code.app.search.factory_member import _available, _rebound, _wildcard, decorator_call
from server.code.app.search.priors import asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.ranked_python import plain_function, production_source, source_lines
from server.code.app.search.related_methods import _eligible, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit


def _enabled(args: ast.arguments, call: ast.Call, flag: str) -> bool:
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    allowed = {a.arg for a in (*args.args, *args.kwonlyargs)}
    required = set(positional[: len(positional) - len(args.defaults)])
    required.update(
        a.arg
        for a, default in zip(args.kwonlyargs, args.kw_defaults, strict=True)
        if default is None
    )
    passed = {k.arg: k.value for k in call.keywords if k.arg}
    if (
        len(passed) != len(call.keywords)
        or len(call.args) > len(positional)
        or any(isinstance(a, ast.Starred) for a in call.args)
        or not passed.keys() <= allowed.difference(positional[: len(call.args)])
    ):
        return False
    passed.update(zip(positional, call.args, strict=False))
    value = passed.get(flag)
    return required <= passed.keys() and isinstance(value, ast.Constant) and value.value is True


def _forwarded(fn: ast.FunctionDef, call: ast.Call) -> tuple[str, str] | None:
    # Both the decorated function and the selected callback must reach the returned wrapper.
    match fn.body[-2:]:
        case [
            ast.FunctionDef(
                decorator_list=[], body=[assign, ast.Return(value=ast.Call() as wrap)]
            ) as inner,
            ast.Return(value=ast.Name(id=name)),
        ] if inner.name == name:
            pass
        case _:
            return None
    match assign:
        case ast.Assign(
            targets=[ast.Name(id=alias)],
            value=ast.IfExp(
                test=ast.Name(id=flag),
                body=ast.Attribute(value=ast.Name(id=owner), attr=member),
                orelse=ast.Constant(value=None),
            ),
        ):
            pass
        case _:
            return None
    params = inner.args.posonlyargs + inner.args.args
    passed = {
        a.id for a in [*wrap.args, *(k.value for k in wrap.keywords)] if isinstance(a, ast.Name)
    }
    bindings = binding_counts(ast.walk(fn))
    if (
        len(params) != 1
        or not {params[0].arg, alias} <= passed
        or not _enabled(fn.args, call, flag)
        or bindings[owner]
        or any(bindings[n] != 1 for n in (flag, alias, name, params[0].arg))
        or sum(isinstance(n, ast.Return) for n in ast.walk(fn)) != 2
        or any(
            namespace_access(n) or isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)
        )
        or writes_attribute(ast.walk(fn), {member})
    ):
        return None
    return owner, member


def _fields(fn: ast.FunctionDef) -> set[str]:
    # A read elsewhere in the method need not contribute to its return value.
    args = fn.args.posonlyargs or fn.args.args
    if not args or binding_counts(ast.walk(fn))[args[0].arg] != 1:
        return set()
    fields: set[str] = set()
    for node in ast.walk(fn):
        match node:
            case ast.Return(value=ast.Call(func=ast.Name(id=name), args=values)) if (
                name == args[0].arg
            ):
                fields.update(a.attr for a in values if isinstance(a, ast.Attribute))
            case ast.Return() | ast.Yield() | ast.YieldFrom():
                return set()
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef() if node is not fn:
                return set()
    return fields


def _known_prefix(unit: CodeUnit, source: str, fn: ast.FunctionDef) -> bool:
    # A function chunk may repeat its docstring above the physical lines.
    # Other prefixes can contain decorators that would change the binding.
    prefix = unit.body[: -len(source)].strip()
    return not prefix or prefix == (ast.get_docstring(fn, clean=False) or "").strip()


def place_python_callback(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> list[CodeUnit]:
    if not ranked or "@" not in query or not ranked[0].path.endswith(".py"):
        return ranked
    from server.code.app.search.function_question import asks_for_behavior_source

    query = " ".join(query.split())
    root = ranked[0]
    root_source = "".join(source_lines(root))
    if (
        len(ranked) <= _FIRST_PAGE
        or not st.definition_rows
        or not _eligible(st, ranked, query)
        or any(u.namespace for u in hidden)
        or str(st.definition_rows[0]["chunk_id"]) != root.unit_id
        or len(query) > 2048
        or query.count("@") != 1
        or not query.endswith("?")
        or not (match := re.search(r"(?<![\w.])@(\w+)\s*\(", query))
        or match[1] != bare_name(root.symbol)
        or len(re.findall(rf"\b{re.escape(match[1])}\s*\(", query)) != 1
        or not production_source(root)
        or is_generated_file(root.path)
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or not (parsed := decorator_call(query, match))
        or not (fn := plain_function(root, []))
        or not _known_prefix(root, root_source, fn)
        or not (target := _forwarded(fn, parsed[0]))
    ):
        return ranked
    owner, member = target
    scope = f"{root.symbol.partition('::')[0]}::{owner}"
    symbol = f"{scope}::{member}"
    rows = [u for u in (*ranked, *hidden) if u.path == root.path]
    keys = {root.symbol, scope, symbol}
    hits = {u.symbol: i for i, u in enumerate(ranked[:_POOL_KEEP]) if u.path == root.path}
    if (
        not keys <= hits.keys()
        or sum(unnumbered(u.symbol) in keys for u in rows) != len(keys)
        or min(hits[symbol], hits[scope]) < _FIRST_PAGE
        or _rebound(root, rows)
        or any(_wildcard(u) for u in rows if u.kind in {"file_header", "other"})
    ):
        return ranked
    method, outline = ranked[hits[symbol]], ranked[hits[scope]]
    lines = source_lines(method)
    source = "".join(lines)
    callback = python_function(source)
    if (
        method.kind != "function"
        or not isinstance(callback, ast.FunctionDef)
        or not _known_prefix(method, source, callback)
        or not callback.col_offset
        or callback.name != member
        or len(callback.decorator_list) != 1
        or not isinstance(decorator := callback.decorator_list[0], ast.Name)
        or decorator.id != "classmethod"
        or "".join(lines[:2]).rstrip() not in outline.body
        or not (root.end_line < outline.start_line or outline.end_line < root.start_line)
        or not _available(method, callback, rows, check_module=True)
    ):
        return ranked
    # The outline names the positional fields that the callback returns.
    names = set(re.findall(r"\b\w+\b", query[: match.start()] + " " + query[parsed[1] :]))
    if not _fields(callback).intersection(names, re.findall(r"\b\w+\b", outline.body)):
        return ranked
    # Keep direct calls and the other methods of a named receiver on the page.
    page = ranked[:_FIRST_PAGE]
    scopes = {
        u.symbol.rpartition("::")[0]
        for u in page
        if u.symbol.count("::") == 2 and bare_name(u.symbol) in names
    }
    reads = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    reads.update(
        n.func.attr
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    )
    reserved = tuple(
        i
        for i, u in enumerate(page)
        if u.symbol.rpartition("::")[0] in scopes or bare_name(unnumbered(u.symbol)) in reads
    )
    return _place(st, ranked, query, hidden, (0, hits[symbol], hits[scope]), reserved=reserved)
