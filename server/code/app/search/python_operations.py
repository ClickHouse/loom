"""Resolve operations on a Python instance before spreading results across files."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.python_bindings import binding_counts
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.receiver_methods import (
    _calls,
    _consistent_outlines,
    _Function,
    _method,
    _outline_source,
    _unchanged,
)
from server.code.app.search.state import _POOL
from server.code.domain.anchor import unnumbered
from server.code.domain.units import CodeUnit

_MEMBER = re.compile(r"(?<![\w.])([a-z_]\w*)\.(\w+)\(")
_KEY_WRITE = re.compile(
    r"\b(?:overwrit(?:e|ing)|assign(?:ing)?(?: to)?) "
    r"(?:(?:(?:an?|the|one|existing|first|second) ){0,3}(?:key|entry)(?: (?:with|to) '')?"
    r"|'' (?:with|to) '')(?=[.?!](?: |$))",
    re.IGNORECASE,
)


def _methods(ranked: list[CodeUnit], scope: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for i, u in enumerate(ranked):
        if u.path != ranked[0].path:
            continue
        owner, _, name = unnumbered(u.symbol).rpartition("::")
        if owner == scope:
            if name in result or unnumbered(u.symbol) != u.symbol:
                return {}
            result[name] = i
    return result


def _paired_calls(methods: dict[str, int], query: str, owner: str) -> tuple[int, ...]:
    """An instance name can tie invocations together even without a constructor call."""
    mentions = _MEMBER.findall(query)
    calls = list(dict.fromkeys(mentions))
    if len(calls) != 2 or calls[0][0] != calls[1][0]:
        return ()
    instance = calls[0][0]
    # "A Stream instance x" and "an empty stream x" bind x. Two
    # matching method names on an unrelated object are not enough.
    owners = set(re.findall(rf"\b(?i:{owner}) (?:instance |object )?([a-z_]\w*)\b", query))
    if (
        instance not in owners
        # Other uses can rebind the object or replace either method.
        or len(re.findall(rf"\b{instance}\b", query)) != len(mentions) + 1
        or re.search(rf"\b{instance}\s*:?=(?!=)|\b{owner}\(", query)
        or any(n not in methods for _, n in calls)
    ):
        return ()
    indices = tuple(methods[n] for _, n in calls)
    if 0 not in indices:
        return ()
    return indices


def _slice_target(fn: ast.FunctionDef) -> str:
    """Follow the returned call only if it receives the slice itself."""
    args = fn.args.posonlyargs + fn.args.args
    if len(args) != 2:
        return ""
    key = args[1].arg
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match body:
        case [
            ast.If(
                test=ast.Call(
                    func=ast.Name(id="isinstance"),
                    args=[ast.Name(id=arg), ast.Name(id="slice")],
                    keywords=[],
                ),
                body=branch,
            ),
            *_,
        ] if arg == key:
            body = branch
    match body:
        case [
            ast.Return(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="self"), attr=method),
                    args=[ast.Name(id=passed)],
                    keywords=[],
                )
            )
        ] if passed == key:
            return method
    return ""


def _slice_read(
    ranked: list[CodeUnit], methods: dict[str, int], query: str, name: str
) -> tuple[int, ...]:
    # A slice and next() on the same object may both advance its iterator.
    # A projection or another call after the constructor changes the value
    # bound to the local. Require the complete expression to end here.
    binding = re.search(
        rf"(?<![\w.])(\w+)\s*=\s*(?:\w+\.)*{name}\([^()]*\)"
        r"(?:[.,;] | (?:and|then|before) )(?:then )?(?:I |we )?",
        query,
    )
    if not binding or "__getitem__" not in methods or "__next__" not in methods:
        return ()
    alias = binding[1]
    rest = query[binding.end() :]
    if (
        not alias.isidentifier()
        # The only occurrences are the assignment, the read and next().
        # A loop target, annotation or other use can change the binding.
        or len(re.findall(rf"\b{alias}\b", query)) != 3
        or not re.search(rf"(?<![\w.])next\(\s*{alias}\s*\)", rest)
        or not re.match(
            rf"(?:read|evaluate|take|print|return) {alias}"
            r"\[(?:-?\d+)?:(?:-?\d+)?(?::(?:-?\d+)?)?\](?!\s*[-+*/%@&|^<>]*=(?!=))",
            rest,
        )
    ):
        return ()
    get = methods["__getitem__"]
    if not isinstance(fn := _method(ranked[get]), ast.FunctionDef):
        return ()
    target = _slice_target(fn)
    return (get, methods[target], methods["__next__"]) if target in methods else ()


def _forwards(fn: ast.FunctionDef, base: str) -> bool:
    """A default can capture the base operation when the class is defined."""
    args = [*fn.args.posonlyargs, *fn.args.args]
    counts = binding_counts(ast.walk(fn))
    if len(args) < 4 or any(counts[p.arg] != 1 for p in args[:3]):
        return False
    captured = {
        param.arg
        for param, default in zip(reversed(args), reversed(fn.args.defaults), strict=False)
        if param not in args[:3]
        and isinstance(default, ast.Attribute)
        and default.attr == fn.name
        and isinstance(default.value, ast.Name)
        and default.value.id == base
        and counts[param.arg] == 1
    }
    if len(captured) != 1:
        return False
    for stmt in fn.body:
        match stmt:
            case ast.Expr(value=ast.Call(func=ast.Name(id=callee), args=passed, keywords=[])):
                if callee in captured and len(passed) == 3:
                    return all(
                        isinstance(arg, ast.Name) and arg.id == declared.arg
                        for arg, declared in zip(passed, args[:3], strict=True)
                    )
    return False


def _write(ranked: list[CodeUnit], methods: dict[str, int], query: str) -> tuple[int, ...]:
    # Follow the base writer only when it calls back into the named type.
    write = _KEY_WRITE.search(query)
    if "__setitem__" not in methods or not write or "[" in query:
        return ()
    first = ranked[0]
    module, _, name = first.symbol.rpartition("::")
    # A separate setup clause can switch to another object. Only follow a
    # constructor immediately followed by the write, allowing literal data.
    item = r"'' (?:mapped to|set to|as|with value|=>|->) ''"
    if not re.search(
        rf"\b{name}\([^()]*\)(?: with {item}(?:(?:, | and | followed by | then ){item})*)?"
        r"(?:\. |, then | and )(?:I |we )?$",
        query[: write.start()],
    ):
        return ()
    parent = re.fullmatch(
        rf"class\s+{name}\s*\(\s*(\w+)\s*\)\s*:\s*", _outline_source(first).partition("\n")[0]
    )
    if not parent or parent[1] == name:
        return ()
    entry = methods["__setitem__"]
    if not isinstance(fn := _method(ranked[entry]), ast.FunctionDef) or not _forwards(
        fn, parent[1]
    ):
        return ()
    base = _methods(ranked, f"{module}::{parent[1]}")
    if (
        "__setitem__" not in base
        or ranked[base["__setitem__"]].end_line >= first.start_line
        or not (setter := _method(ranked[base["__setitem__"]]))
    ):
        return ()
    callbacks = _calls(setter, include_discarded=True) & methods.keys()
    if len(callbacks) != 1:
        return ()
    return entry, base["__setitem__"], methods[callbacks.pop()]


def _consistent(
    ranked: list[CodeUnit],
    hidden: Sequence[CodeUnit],
    indices: tuple[int, ...],
    *,
    settings: frozenset[str] = frozenset(),
) -> bool:
    scopes = {ranked[i].symbol.rpartition("::")[0] for i in indices}
    functions: list[_Function] = []
    for i in indices:
        unit = ranked[i]
        if not (source := "".join(source_lines(unit))):
            return False
        # Leading comments can be copied into the indexed body in addition
        # to the physical span. Do not strip an unaccounted decorator.
        prefix = unit.body[: -len(source)]
        if prefix and all(
            not line.strip() or line.lstrip().startswith("#") for line in prefix.split("\n")
        ):
            unit = unit.model_copy(update={"body": source})
        fn = _method(unit)
        if not isinstance(fn, ast.FunctionDef):
            return False
        functions.append(fn)
    checked = list(indices)
    for scope in scopes:
        outlines = [u for u in ranked if u.symbol == scope and u.path == ranked[0].path]
        methods = _methods(ranked, scope)
        if len(outlines) != 1 or not methods:
            return False
        header = _outline_source(outlines[0]).partition("\n")[0]
        module, _, name = scope.rpartition("::")
        plain = re.fullmatch(
            rf"class\s+{name}\s*(?:\(\s*(?:object|collections\.abc\.\w+)?\s*\))?\s*:\s*",
            header,
        )
        # A separate constructor in a parent we did not check can replace
        # the selected method even if the subclass declares it directly.
        if not plain:
            base = re.fullmatch(rf"class\s+{name}\s*\(\s*(\w+)\s*\)\s*:\s*", header)
            if not base or base[1] == name or f"{module}::{base[1]}" not in scopes:
                return False
        if "__init__" in methods:
            checked.append(methods["__init__"])
        slots = {key: [i] for key, i in methods.items()}
        if not _unchanged(ranked, slots, functions, hidden, settings=settings):
            return False
    return _consistent_outlines(ranked, hidden, scopes, checked)


def _names_owner(
    ranked: list[CodeUnit], hidden: list[CodeUnit], module: str, owner: str, query: str
) -> bool:
    # A bare class name is insufficient if two production definitions match it.
    names = re.findall(rf"(?<![\w.])((?:\w+\.)*){owner}\b", query)
    source = module.removesuffix(".__init__")
    # A package can expose a class from a direct child. Require the
    # class itself to lead and check competing definitions below.
    package = module.rpartition(".")[0] if ranked[0].kind == "class_skeleton" else ""
    if not names or any(
        prefix and prefix != package + "." and not ("." + source + ".").endswith("." + prefix)
        for prefix in names
    ):
        return False
    for unit in (*ranked, *hidden):
        candidate = unnumbered(unit.symbol)
        if unit.kind == "function" and candidate.count("::") == 2:
            candidate = candidate.rpartition("::")[0]
        elif unit.kind != "class_skeleton":
            continue
        leaf = candidate.rpartition("::")[2]
        if leaf not in query or not production_source(unit, methods=True):
            continue
        if leaf == owner and (unit.path != ranked[0].path or candidate != f"{module}::{owner}"):
            return False
        if leaf != owner and leaf[:1].isupper() and re.search(rf"\b{re.escape(leaf)}\b", query):
            return False
    return True


def select_operations(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> tuple[int, ...]:
    from server.code.app.search.function_question import (
        _QUOTED_INPUT,
        asks_for_behavior_source,
    )

    first = ranked[0]
    if (
        len(ranked) + len(hidden) > 3 * _POOL
        or first.kind not in {"function", "class_skeleton"}
        or first.symbol.count("::") != (2 if first.kind == "function" else 1)
        or not production_source(first, methods=True)
        or not query.endswith("?")
        or len(query) > MAX_BODY_CHARS
        # Inline code can rebind the receiver or supply a different target.
        # The literal filter would remove the whole span before those checks.
        or "`" in query
    ):
        return ()
    prose = _QUOTED_INPUT.sub("''", query)
    module, owner, *_ = first.symbol.split("::")
    if (
        not owner.isidentifier()
        or not re.search(rf"\b{owner}\b", prose)
        or re.search(rf"\b{owner}\b\s*(?:\.\s*\w+\s*)?=(?!=)|\b(?:setattr|delattr)\(", prose)
        or not asks_for_implementation(prose)
        or not asks_for_behavior_source(query)
    ):
        return ()
    scope = f"{module}::{owner}"
    methods = _methods(ranked, scope)
    if first.kind == "function":
        indices = _paired_calls(methods, prose, owner)
    elif re.search(rf"\b{owner}\(", prose):
        indices = _slice_read(ranked, methods, prose, owner) or _write(ranked, methods, prose)
    else:
        return ()
    if (
        not indices
        or len(set(indices)) != len(indices)
        or not _names_owner(ranked, hidden, module, owner, prose)
        or not _consistent(ranked, hidden, indices)
    ):
        return ()
    return indices
