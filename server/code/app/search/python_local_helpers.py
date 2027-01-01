"""Keep a called Python function with the local defaults it consumes."""

from __future__ import annotations

import ast
import re

from server.code.app.search.constructors import _initializer
from server.code.app.search.factory_member import _rebound, _wildcard, decorator_call
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.public_import import (
    _changes_receiver,
    _class_body,
    _module,
    imported_function,
)
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_branches import _callee, _function
from server.code.app.search.ranked_python import plain_function, source_lines
from server.code.app.search.receiver_methods import _OVERRIDES, _calls, _outline_source
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit


def _exported(root: CodeUnit, rows: list[CodeUnit], package: str, name: str) -> bool:
    directory, _, file = root.path.rpartition("/")
    if package == file.removesuffix(".py"):
        return True
    if package != directory.rpartition("/")[2]:
        return False
    path = directory + "/__init__.py"
    parts = sorted((u for u in rows if u.path == path), key=lambda u: u.start_line)
    if not parts or parts[0].start_line != 1 or sum(len(u.body) for u in parts) > MAX_BODY_CHARS:
        return False
    # An import list can straddle two adjacent file chunks.
    text = ""
    end = 0
    for part in parts:
        if part.start_line <= end or part.symbol or not (lines := source_lines(part)):
            return False
        if part.start_line != end + 1:
            # Never close an import across missing source.
            if not _module(text, path):
                return False
            text += "\n"
        text += "".join(lines)
        end = part.end_line
    try:
        return imported_function(path, name, {path: text}, {root.path}) == root.path
    except (SyntaxError, ValueError, RecursionError):
        return False


def _callback(fn: ast.FunctionDef, call: ast.Call) -> str:
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    if len(call.args) > len(positional) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return ""
    supplied = {arg.arg for arg in positional[: len(call.args)]}
    allowed = {a.arg for a in (*args.args, *args.kwonlyargs)}
    for kw in call.keywords:
        if not kw.arg or kw.arg in supplied or kw.arg not in allowed:
            return ""
        supplied.add(kw.arg)
    required = positional[: len(positional) - len(args.defaults)]
    required.extend(a for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None)
    if any(a.arg not in supplied for a in required):
        return ""
    defaults = [
        *zip(reversed(positional), reversed(args.defaults), strict=False),
        *zip(args.kwonlyargs, args.kw_defaults, strict=True),
    ]
    bindings = binding_counts(ast.walk(fn))
    calls = {
        n.func.id
        for stmt in fn.body
        for n in ast.walk(stmt)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    targets = [
        value.id
        for param, value in defaults
        if isinstance(value, ast.Name)
        and param.arg not in supplied
        and param.arg in calls
        and bindings[param.arg] == 1
    ]
    return targets[0] if len(targets) == 1 else ""


def _receiver(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    fn: ast.FunctionDef,
    owner: str,
) -> tuple[int, ...]:
    root = ranked[0]
    scope = root.symbol.rpartition("::")[0]
    calls = _calls(fn)
    if len(calls) != 1 or fn.name in calls:
        return ()
    name = calls.pop()
    target = _callee(ranked, root, f"{scope}::{name}")
    outline = _callee(ranked, root, scope)
    if target is None or outline is None:
        return ()
    cls = ranked[outline]
    init = _initializer(ranked, cls)
    if (
        init is None
        or init >= _POOL_KEEP
        or cls.kind != "class_skeleton"
        or cls.elided
        or len(cls.body) > MAX_BODY_CHARS
        or not (setup := plain_function(ranked[init], hidden))
        or not (helper := plain_function(ranked[target], []))
        or not all(
            cls.start_line < ranked[i].start_line <= ranked[i].end_line <= cls.end_line
            for i in (0, init, target)
        )
    ):
        return ()
    members = {fn.name, name, "__init__"}
    # The outline retains a stub for each method and full overload signatures.
    source = re.sub(
        r"(?m)^([ \t]+)def (\w+)\(.*(?::|(?=\n[ \t]+#))$",
        r"\1def \2(): pass",
        _outline_source(cls),
    )
    parsed = _module(source, cls.path)
    if not source.startswith(f"class {owner}:") or not parsed:
        return ()
    body = _class_body(parsed[0], parsed[1], owner, members)
    if not body or binding_counts(ast.walk(parsed[0])).keys() & _OVERRIDES:
        return ()
    for method in (setup, fn, helper):
        args = method.args.posonlyargs or method.args.args
        if (
            not args
            or args[0].arg != "self"
            or binding_counts(ast.walk(method))["self"] != 1
            or writes_attribute(ast.walk(method), members)
            or any(
                _changes_receiver(n)
                for n in ast.walk(method)
                if not (
                    isinstance(n, ast.Attribute)
                    and n.attr == "__class__"
                    and isinstance(n.ctx, ast.Load)
                    and isinstance(n.value, ast.Name)
                    and n.value.id != "self"
                )
            )
        ):
            return ()

    # Only include a constructor when the callee reads the state it sets.
    def fields(method: ast.FunctionDef, context: type[ast.expr_context]) -> set[str]:
        return {
            n.attr
            for n in ast.walk(method)
            if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name)
            and n.value.id == "self"
            and isinstance(n.ctx, context)
        }

    used = fields(setup, ast.Store) & fields(helper, ast.Load)
    if not any(field in ranked[init].body for field in used):
        return ()
    return (0, target, init)


def select_local_helpers(
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
) -> tuple[str, tuple[int, ...]] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    root = ranked[0]
    name = bare_name(root.symbol)
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not name.isidentifier()
        or name not in query
        or root.symbol.count("::") not in (1, 2)
        or not (fn := _function(root))
    ):
        return None
    owner = root.symbol.split("::")[1] if fn.col_offset else ""
    prefix = re.escape(owner) + r"\(\)\." if owner else ""
    matches = list(re.finditer(rf"(?<![\w.])((?:(\w+)\.)?{prefix}{re.escape(name)})\s*\(", query))
    if len(matches) != 1 or not (parsed := decorator_call(query, matches[0])):
        return None
    match = matches[0]
    call, end = parsed
    subject = query[: match.end()] + ")" + query[end:]
    # A decorator in the setup can have the same name as a lookup verb.
    subject = re.sub(r"(?<![\w.])@\w+\.\w+\b(?=[^?]*\. )", "@decorator", subject)
    if not asks_for_behavior_source(subject):
        return None
    rows = [*ranked, *hidden]
    if match[2]:
        if not _exported(root, rows, match[2], owner or name):
            return None
    elif any(
        u.path != root.path and unnumbered(u.symbol).endswith("::" + root.symbol.partition("::")[2])
        for u in rows
    ):
        return None
    local = [u for u in rows if u.path == root.path]
    if any(_wildcard(u) for u in local if not u.symbol) or any(u.namespace for u in hidden):
        return None
    if owner:
        scope = root.symbol.rpartition("::")[0]
        if any(
            unnumbered(u.symbol) == scope
            or (u.symbol != unnumbered(u.symbol) and unnumbered(u.symbol) == f"{scope}::__init__")
            for u in hidden
            if u.path == root.path
        ):
            return None
        selected = _receiver(ranked, hidden, fn, owner)
    else:
        target = _callback(fn, call)
        index = _callee(ranked, root, f"{root.symbol.partition('::')[0]}::{target}")
        if (
            not target
            or index is None
            or ranked[index].end_line >= root.start_line
            or not _function(ranked[index])
        ):
            return None
        selected = (0, index)
    if not selected or selected[1] < _FIRST_PAGE:
        return None
    units = [ranked[i] for i in selected]
    for unit in units[:2]:
        if sum(unnumbered(u.symbol) == unit.symbol for u in local) != 1 or _rebound(unit, local):
            return None
    if not group_subject(subject, ranked[:_FIRST_PAGE], tuple(u.unit_id for u in units)):
        return None
    return subject, selected
