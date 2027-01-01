"""Keep sibling methods that branch on options from one public Python call."""

from __future__ import annotations

import ast
import re

from server.code.app.search.factory_member import decorator_call
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_context_manager import _arguments
from server.code.app.search.python_operations import _consistent, _methods
from server.code.app.search.ranked_python import plain_function, production_source
from server.code.app.search.receiver_methods import _calls, _method
from server.code.app.search.state import _POOL
from server.code.domain.anchor import unnumbered
from server.code.domain.units import CodeUnit


def _options(entry: CodeUnit, query: str) -> set[str]:
    """Only count explicit keyword arguments to the public wrapper."""
    from server.code.app.search.function_question import _QUOTED_INPUT, asks_for_behavior_source

    module, _, name = entry.symbol.partition("::")
    package = module.removesuffix(".__init__").rpartition(".")[2]
    if not package.isidentifier() or not name.isidentifier():
        return set()
    selector = rf"(?<![\w.])({package}\.{name})\s*\("
    matches = list(re.finditer(selector, query))
    if (
        len(matches) != 1
        or not re.search(selector, _QUOTED_INPUT.sub(" ", query.replace("`", "")))
        or not (parsed := decorator_call(query, matches[0]))
        or not asks_for_behavior_source(query)
    ):
        return set()
    call, end = parsed
    outside = query[: matches[0].start()] + query[end:]
    fn = plain_function(entry, [])
    if (
        "(" in outside
        or "#" in query
        or re.search(rf"\b{package}\b", outside)
        or not 2 <= len(call.keywords) <= 6
        or any(n is not call and isinstance(n, ast.Call) for n in ast.walk(call))
        or not fn
        or not fn.args.kwarg
        or _arguments(fn, call, bound=False) is None
    ):
        return set()
    # A function can accept a keyword and then discard it. Look for
    # the original dictionary passed through the returned call.
    kwarg = fn.args.kwarg.arg
    final = fn.body[-1]
    fields = {k.arg for k in call.keywords if k.arg}
    if (
        not isinstance(final, ast.Return)
        or not isinstance(final.value, ast.Call)
        or not any(
            k.arg is None and isinstance(k.value, ast.Name) and k.value.id == kwarg
            for k in final.value.keywords
        )
        or sum(isinstance(n, ast.Name) and n.id == kwarg for n in ast.walk(fn)) != 1
        or fields & binding_counts(ast.walk(fn)).keys()
    ):
        return set()
    return fields


def _stored(init: CodeUnit, fields: set[str]) -> bool:
    if not isinstance(fn := _method(init), ast.FunctionDef):
        return False
    params = {n.arg for n in [*fn.args.args, *fn.args.kwonlyargs]}
    bindings = binding_counts(ast.walk(fn))
    if not fields <= params or any(bindings[n] != 1 for n in fields):
        return False
    stored: set[str] = set()
    for stmt in fn.body:
        match stmt:
            case ast.Assign(
                targets=[ast.Attribute(value=ast.Name(id="self"), attr=name)],
                value=ast.Name(id=param),
            ) if name == param and name in fields:
                if name in stored:
                    return False
                stored.add(name)
            case _:
                if writes_attribute(ast.walk(stmt), fields):
                    return False
    return fields == stored


def _guards(fn: ast.FunctionDef) -> set[str]:
    """Check direct conditions, not comments, method calls or attribute writes."""
    names = set()
    for branch in ast.walk(fn):
        if not isinstance(branch, ast.If | ast.IfExp):
            continue
        test = branch.test
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            test = test.operand
        if isinstance(test, ast.Compare):
            test = test.left
        if (
            isinstance(test, ast.Attribute)
            and isinstance(test.value, ast.Name)
            and test.value.id == "self"
        ):
            names.add(test.attr)
    return names


def select_readers(ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]) -> tuple[int, ...]:
    root, entry = ranked[:2]
    if (
        len(query) > MAX_BODY_CHARS
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or root.symbol.count("::") != 2
        or root.path.rpartition("/")[0] != entry.path.rpartition("/")[0]
        or root.kind != "function"
        or entry.kind != "function"
        or entry.via != "both"
        or not production_source(entry)
        or not production_source(root, methods=True)
        or not (options := _options(entry, query))
        or not isinstance(fn := _method(root), ast.FunctionDef)
        or not options <= _guards(fn)
        or not (helpers := _calls(fn))
    ):
        return ()
    scope = root.symbol.rpartition("::")[0]
    module, _, name = entry.symbol.partition("::")
    package = module.removesuffix(".__init__").rpartition(".")[2]
    for u in ranked:
        if u is entry or u.kind != "function":
            continue
        mod, _, symbol = unnumbered(u.symbol).partition("::")
        if symbol == name and mod.removesuffix(".__init__").rpartition(".")[2] == package:
            return ()
    methods = _methods(ranked, scope)
    init = methods.get("__init__")
    if init is None or not _stored(ranked[init], options):
        return ()
    candidates = [
        i
        for i in methods.values()
        if i not in {0, init} and any(f"self.{option}" in ranked[i].body for option in options)
    ]
    if not 1 <= len(candidates) <= 8:
        return ()
    peers = [
        i
        for i in candidates
        if isinstance(peer := _method(ranked[i]), ast.FunctionDef)
        and options & _guards(peer)
        and helpers & _calls(peer)
    ]
    if (
        len(peers) != 1
        or ranked[peers[0]].via != "both"
        or writes_attribute(ast.walk(fn), options)
        or not (reader := _method(ranked[peers[0]]))
        or writes_attribute(ast.walk(reader), options)
    ):
        return ()
    pair = (0, peers[0])
    selected = {entry.symbol, root.symbol, ranked[peers[0]].symbol, ranked[init].symbol}
    if any(unnumbered(u.symbol) in selected for u in hidden) or not _consistent(
        ranked, hidden, pair
    ):
        return ()
    return (*pair, init)
