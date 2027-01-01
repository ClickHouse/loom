"""Select the ranked Python helper that explains a named call's branch."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

from server.code.app.search.constructors import _initializer
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_mapping import mapping_helpers
from server.code.app.search.ranked_python import plain_function, production_source, source_lines
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit
from server.settings import settings


@dataclass(frozen=True)
class PythonBranch:
    members: tuple[int, ...]
    fixed: int
    entry: int | None = None


def _function(unit: CodeUnit) -> ast.FunctionDef | None:
    if not production_source(unit, methods=True) or not (fn := plain_function(unit, [])):
        return None
    source = "".join(source_lines(unit))
    if unit.body[: -len(source)].strip() not in source:
        return None
    if unit.symbol.count("::") == 2:
        args = fn.args.posonlyargs or fn.args.args
        if not args or args[0].arg != "self" or binding_counts(ast.walk(fn))["self"] != 1:
            return None
    if any(
        namespace_access(node)
        or isinstance(node, (ast.ClassDef, ast.Lambda, ast.AsyncFunctionDef))
        or (isinstance(node, ast.FunctionDef) and node is not fn)
        for node in ast.walk(fn)
    ):
        return None
    return fn


def _callee(ranked: list[CodeUnit], caller: CodeUnit, symbol: str) -> int | None:
    for i, unit in enumerate(ranked[:_POOL_KEEP]):
        if unit.path == caller.path and unit.symbol == symbol:
            return i
    return None


def _literal_branch(
    ranked: list[CodeUnit], query: str, start: int, hidden: list[CodeUnit]
) -> tuple[int, ...]:
    """Follow a returned function into the branch for a literal mapping key."""
    caller = ranked[start]
    module = caller.symbol.partition("::")[0]
    if not (fn := _function(caller)):
        return ()
    returns = [n.value for n in ast.walk(fn) if isinstance(n, ast.Return)]
    if len(returns) != 1 or not isinstance(call := returns[0], ast.Call):
        return ()
    if not isinstance(call.func, ast.Name) or binding_counts(ast.walk(fn))[call.func.id]:
        return ()
    middle = _callee(ranked, caller, f"{module}::{call.func.id}")
    if middle is None or middle >= _FIRST_PAGE or not (dispatch := _function(ranked[middle])):
        return ()

    def resolve(name: str) -> tuple[bool, ast.FunctionDef | None]:
        symbol = f"{module}::{name}"
        matches = [
            u
            for u in (*ranked, *hidden)
            if u.path == caller.path and unnumbered(u.symbol) == symbol
        ]
        if len(matches) != 1 or matches[0].symbol != symbol:
            return bool(matches), None
        return True, _function(matches[0])

    names = mapping_helpers(fn, query, call, dispatch, resolve)
    if len(names) != 1:
        return ()
    target = names.pop()
    if binding_counts(ast.walk(dispatch))[target]:
        return ()
    last = _callee(ranked, caller, f"{module}::{target}")
    if last is None or not _function(ranked[last]):
        return ()
    return start, middle, last


def _references_visible(ranked: list[CodeUnit], group: set[int], functions: list[CodeUnit]) -> bool:
    # Any step can use a validator, transform or emitter already on the
    # page. Keep its rank even when passed as a callback or via an alias.
    visible = {
        bare_name(unnumbered(u.symbol))
        for i, u in enumerate(ranked[:_FIRST_PAGE])
        if u.symbol and i not in group
    }
    if not visible:
        return False
    for unit in functions:
        fn = _function(unit)
        if not fn:
            return True
        for statement in fn.body:
            for node in ast.walk(statement):
                match node:
                    case (
                        ast.Name(id=name, ctx=ast.Load()) | ast.Attribute(attr=name, ctx=ast.Load())
                    ):
                        if name in visible:
                            return True
    return False


def _guarded_hook(ranked: list[CodeUnit], query: str, entry: int) -> tuple[int, ...]:
    """A decorator registers the same event the callee guards with a flag."""
    hook, caller = ranked[entry], ranked[1 - entry]
    scope = caller.symbol.rpartition("::")[0]
    event = bare_name(hook.symbol)
    if (
        caller.symbol.count("::") != 2
        or not production_source(hook)
        or not re.search(rf"@{re.escape(event)}\b", query)
        or not (register := _function(hook))
        or not (fn := _function(caller))
    ):
        return ()
    tags = {
        arg.id
        for stmt in register.body
        if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Call)
        for arg in stmt.value.args
        if isinstance(arg, ast.Name) and arg.id.isupper()
    }
    if len(tags) != 1:
        return ()
    tag = tags.pop()
    if binding_counts(ast.walk(register))[tag]:
        return ()
    # A helper, superclass or second instance method can fire the event.
    # A typing cast only returns its second argument. Still visit both
    # arguments so it cannot hide another call.
    calls = []
    for stmt in fn.body:
        for node in ast.walk(stmt):
            match node:
                case ast.Call(func=ast.Attribute(value=ast.Name(id="typing"), attr="cast")):
                    continue
                case ast.Call():
                    calls.append(node)
    if (
        len(calls) != 1
        or not isinstance(calls[0].func, ast.Attribute)
        or not isinstance(calls[0].func.value, ast.Name)
        or calls[0].func.value.id != "self"
    ):
        return ()
    method = calls[0].func.attr
    flags = [
        kw.arg
        for kw in calls[0].keywords
        if kw.arg and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool)
    ]
    if len(flags) != 1:
        return ()
    flag = flags[0]
    target = _callee(ranked, caller, f"{scope}::{method}")
    if target is None or not (helper := _function(ranked[target])):
        return ()
    bindings = binding_counts(ast.walk(helper))
    if (
        flag not in {a.arg for a in (*helper.args.args, *helper.args.kwonlyargs)}
        or bindings[flag] != 1
        or bindings[tag]
        or writes_attribute(ast.walk(fn), {method})
    ):
        return ()
    for node in ast.walk(helper):
        if isinstance(node, ast.If):
            names = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
            if {flag, tag} <= names:
                return 1 - entry, target
    return ()


def _exception_fields(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> tuple[int, ...]:
    """An exception's initializer can normalize the fields read by a handler."""
    caller, error, owner = ranked[:3]
    if caller.symbol.rpartition("::")[0] == error.symbol:
        owner, error = error, owner
    name = bare_name(error.symbol)
    if (
        not production_source(error)
        or not production_source(owner)
        or caller.path != owner.path
        or caller.symbol.rpartition("::")[0] != owner.symbol
        or not 0 < owner.start_line < caller.start_line <= caller.end_line <= owner.end_line
        or not re.search(rf"\b{re.escape(name)}\s*\(", query)
        or not (fn := _function(caller))
    ):
        return ()
    bindings = binding_counts(ast.walk(fn))
    if bindings[name]:
        return ()
    index = _initializer(ranked + hidden, error)
    if index is None or index >= min(len(ranked), _POOL_KEEP):
        return ()
    init = ranked[index]
    if not 0 < error.start_line < init.start_line <= init.end_line <= error.end_line:
        return ()
    if not (ctor := _function(init)) or not any(
        isinstance(n, ast.Raise)
        and isinstance(n.exc, ast.Call)
        and isinstance(n.exc.func, ast.Name)
        and n.exc.func.id == name
        for n in ast.walk(fn)
    ):
        return ()
    fields = {
        n.attr
        for n in ast.walk(ctor)
        if isinstance(n, ast.Attribute)
        and isinstance(n.ctx, ast.Store)
        and isinstance(n.value, ast.Name)
        and n.value.id == "self"
    }
    requested = fields.intersection(re.findall(r"\b\w+\b", query.rpartition(". ")[2]))
    for node in ast.walk(fn):
        match node:
            case ast.ExceptHandler(type=ast.Name(id=caught), name=str(alias)) if caught == name:
                if bindings[alias] == 1 and any(
                    isinstance(n, ast.Attribute)
                    and isinstance(n.ctx, ast.Load)
                    and isinstance(n.value, ast.Name)
                    and n.value.id == alias
                    and n.attr in requested
                    for n in ast.walk(node)
                ):
                    return 0, index
    return ()


def select_python_branch(
    ranked: list[CodeUnit], query: str, hidden: list[CodeUnit], defined: set[str]
) -> PythonBranch | None:
    from server.code.app.answer_excerpts import called_names, named_targets
    from server.code.app.search.function_question import group_subject

    if len(ranked) < 3 or not query.endswith("?") or "```" in query or "~~~" in query:
        return None
    pins = [i for i, u in enumerate(ranked[:3]) if u.unit_id in defined]
    if len(pins) != len(defined):
        return None
    if len(pins) == 1 and "'" not in query and '"' not in query:
        return None
    targets = named_targets(
        query,
        [ranked[i].symbol for i in pins],
        require_all_within=settings.code_search_places_query_max_words,
    )
    for i in pins:
        unit = ranked[i]
        owners = targets.get(bare_name(unit.symbol))
        if owners is None:
            return None
        if (owners or unit.symbol.count("::") == 2) and unit.symbol not in owners:
            return None
    entry = None
    if len(pins) == 1 and pins[0] < 2:
        if called_names(query) != {bare_name(ranked[pins[0]].symbol)}:
            return None
        members = _literal_branch(ranked, query, pins[0], hidden)
    elif pins == [0, 1] and "@" in query:
        # The caller and its flag check can fit even when the decorator only fits as a card.
        entry = 0 if production_source(ranked[0]) else 1
        members = _guarded_hook(ranked, query, entry)
    elif pins == [1, 2] and all(ranked[i].kind == "class_skeleton" for i in pins):
        members = _exception_fields(ranked, query, hidden)
    else:
        return None
    if not members:
        return None
    group = {*members, *pins}
    units = [ranked[i] for i in group]
    if len({u.path.rpartition("/")[0] for u in units}) != 1:
        return None
    functions = [u for u in units if u.kind == "function"]
    if _references_visible(ranked, group, functions):
        return None
    if any(
        a.path == b.path and a.start_line <= b.end_line and b.start_line <= a.end_line
        for i, a in enumerate(functions)
        for b in functions[:i]
    ):
        return None
    # Even a hidden namesake can change which function the call reaches.
    keys = {(u.path, u.symbol) for u in units}
    if sum((u.path, unnumbered(u.symbol)) in keys for u in (*ranked, *hidden)) != len(units):
        return None
    if not group_subject(query, ranked[:_FIRST_PAGE], tuple(u.unit_id for u in units)):
        return None
    return PythonBranch(members, fixed=pins[-1] + 1, entry=entry)
