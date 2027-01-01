"""Link a call on a Python context manager's result to its yielded wrapper."""

from __future__ import annotations

import ast
import re
from keyword import iskeyword

from server.code.app.search.factory_member import decorator_call
from server.code.app.search.failure_source import _binding
from server.code.app.search.function_question import asks_for_behavior_source
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_callback import _known_prefix
from server.code.app.search.python_operations import _names_owner
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.receiver_methods import _conflicting_outline, _outline_source, _replaced
from server.code.app.search.state import _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.extract.py_member_reads import _binding_nodes, call_bindings
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit


def _arguments(fn: ast.FunctionDef, call: ast.Call, *, bound: bool) -> dict[str, ast.expr] | None:
    """Match explicit arguments, including the implicit class or instance receiver."""
    args = fn.args
    params = [a.arg for a in (*args.posonlyargs, *args.args)]
    offset = int(bound)
    values = {k.arg: k.value for k in call.keywords if k.arg}
    if (
        (bound and not params)
        or args.kwonlyargs
        or any(isinstance(a, ast.Starred) for a in call.args)
        or len(values) != len(call.keywords)
        or values.keys() & set(params[: max(len(args.posonlyargs), offset + len(call.args))])
        or (not args.kwarg and not values.keys() <= set(params))
        or (not args.vararg and offset + len(call.args) > len(params))
    ):
        return None
    values.update(zip(params[offset:], call.args, strict=False))
    required = params[offset : len(params) - len(args.defaults)]
    if set(required) - values.keys():
        return None
    # A keyword accepted by **options does not bind a local with that name.
    return {key: value for key, value in values.items() if key in params}


def _method(unit: CodeUnit) -> ast.FunctionDef | None:
    source = "".join(source_lines(unit))
    fn = python_function(source)
    if (
        unit.kind != "function"
        or not production_source(unit, methods=True)
        or not isinstance(fn, ast.FunctionDef)
        or not fn.col_offset
        or fn.name != unit.symbol.rpartition("::")[2]
        or not _known_prefix(unit, source, fn)
    ):
        return None
    return fn


def _yielded(fn: ast.FunctionDef) -> ast.Call | None:
    match fn.decorator_list:
        case [
            ast.Name(id="classmethod"),
            ast.Name(id="contextmanager")
            | ast.Attribute(value=ast.Name(id="contextlib"), attr="contextmanager"),
        ]:
            pass
        case _:
            return None
    stmt = fn.body[-1]
    if isinstance(stmt, ast.With):
        stmt = stmt.body[-1]
    match stmt:
        case ast.Expr(value=ast.Yield(value=ast.Call(func=ast.Name(id=name)) as call)):
            if (
                not binding_counts(ast.walk(fn))[name]
                and sum(isinstance(n, ast.Yield | ast.YieldFrom) for n in ast.walk(fn)) == 1
            ):
                return call
    return None


def _registered(body: list[ast.stmt], receiver: str, action: str, call: ast.Call) -> bool:
    match body:
        case [ast.FunctionDef(name=name) as fn, ast.Expr(value=ast.Call() as setter)] if (
            name == action
        ):
            pass
        case _:
            return False
    match fn.decorator_list:
        case [] | [ast.Call(func=ast.Name(id="wraps"), args=[ast.Name()], keywords=[])]:
            pass
        case _:
            return False
    match setter.func, setter.args:
        case ast.Attribute(value=ast.Name(id=owner)), [ast.Constant(value=attr), ast.Name(id=ref)]:
            return (
                not setter.keywords
                and owner == receiver
                and ref == attr == action
                and _arguments(fn, call, bound=False) is not None
            )
    return False


def _installs(init: ast.FunctionDef, selector: str, action: str, call: ast.Call) -> bool:
    """The selected arm must register its local function under the invoked name."""
    counts = binding_counts(ast.walk(init))
    params = init.args.posonlyargs or init.args.args
    if init.decorator_list or not params or writes_attribute(ast.walk(init), {action}):
        return False
    receiver = params[0].arg
    if any(counts[name] != 1 for name in (receiver, selector, action)):
        return False
    branch = init.body[-1]
    while isinstance(branch, ast.If):
        match branch.test:
            case ast.Compare(
                left=ast.Name(id=key), ops=[ast.Eq()], comparators=[ast.Constant(value=value)]
            ) if key == selector:
                if value == action:
                    return _registered(branch.body, receiver, action, call)
            case _:
                return False
        if len(branch.orelse) != 1:
            break
        branch = branch.orelse[0]
    return False


def _constructor(
    rows: list[CodeUnit], ranked: list[CodeUnit], manager: CodeUnit, name: str, action: str
) -> int | None:
    directory = manager.path.rpartition("/")[0]
    suffix = f"::{name}::__init__"
    matches = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path.rpartition("/")[0] == directory and u.symbol.endswith(suffix)
    ]
    if len(matches) != 1:
        return None
    i = matches[0]
    unit = ranked[i]
    scope = unit.symbol.rpartition("::")[0]
    module = unit.path.rpartition("/")[2].removesuffix(".py")
    if (
        unit.symbol.count("::") != 2
        or not module.isidentifier()
        or not directory
        or not _binding(rows, manager.path, name, module)
    ):
        return None
    headers = {
        u.start_line: _outline_source(u).partition("\n")[0].strip()
        for u in rows
        if u.path == unit.path
        and u.symbol == scope
        and u.kind == "class_skeleton"
        and len(u.body) <= MAX_BODY_CHARS
    }
    for u in rows:
        if u.path == unit.path.removesuffix(".py") + "/__init__.py":
            return None
        if u.path != unit.path:
            continue
        symbol = unnumbered(u.symbol)
        if u is not unit and symbol in (unit.symbol, f"{scope}::{action}"):
            return None
        if _replaced(u, {name: headers}, {"__init__", action}):
            return None
        if symbol == scope and _conflicting_outline(u, [unit], {"__init__", action}):
            return None
    return i


def _declares(manager: CodeUnit, pieces: list[CodeUnit], *, qualified: bool) -> bool:
    """An outline can retain a class assignment even when its own chunk was dropped."""
    if len(pieces) > 4 or any(
        u.elided
        or u.kind != "class_skeleton"
        or u.symbol != unnumbered(u.symbol)
        or not 0 < len(u.body) <= MAX_BODY_CHARS
        for u in pieces
    ):
        return False
    head, *rest = sorted(pieces, key=lambda u: u.start_line)
    text, end = head.body, head.end_line
    for part in rest:
        if part.start_line != end + 1 or not part.body.startswith(continuation_prefix("#")):
            return False
        text += part.body.partition("\n")[2]
        end = part.end_line
    # A split outline can end at the method header rather than its last statement.
    if not 0 < head.start_line < manager.start_line <= end:
        return False
    source = _outline_source(head.model_copy(update={"body": text}))
    # Replace only elided headers. Full suites must keep their original scope.
    source = re.sub(
        r"(?m)^([ \t]+)(?:async[ \t]+)?def[ \t]+(\w+)[ \t]*[(\[].*\n" + re.escape(_ELIDE_DEFAULT),
        r"\1def \2(): pass\n",
        source,
    )
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    _, owner, method = manager.symbol.split("::")
    if len(body) != 1 or not isinstance(cls := body[0], ast.ClassDef) or cls.name != owner:
        return False
    nodes = _binding_nodes(ast.Module(body=cls.body, type_ignores=[]))
    if binding_counts(nodes)[method] != 1 or writes_attribute(nodes, {method}):
        return False
    # Decorators resolve in the class namespace as it stood at the definition.
    for i, stmt in enumerate(cls.body):
        if isinstance(stmt, ast.FunctionDef) and stmt.name == method:
            prior = _binding_nodes(ast.Module(body=cls.body[:i], type_ignores=[]))
            names = {"classmethod", "contextlib" if qualified else "contextmanager"}
            return not names.intersection(binding_counts(prior)) and not (
                qualified and writes_attribute(prior, {"contextmanager"})
            )
    return False


def _shadows_contextlib(unit: CodeUnit) -> bool:
    if not _replaced(unit, {"contextlib": {}}, {"contextmanager"}):
        return False
    try:
        nodes = _binding_nodes(ast.parse(unit.body))
    except (SyntaxError, ValueError, RecursionError):
        return True
    return binding_counts(nodes)["contextlib"] != 1 or not any(
        isinstance(node, ast.Import)
        and any(item.name == "contextlib" and not item.asname for item in node.names)
        for node in nodes
    )


def _available(manager: CodeUnit, rows: list[CodeUnit], *, qualified: bool) -> bool:
    """Visible replacements invalidate even an otherwise resolved manager."""
    module, owner, method = manager.symbol.split("::")
    outlines = []
    for u in rows:
        if u.path != manager.path:
            continue
        symbol = unnumbered(u.symbol)
        if qualified and (symbol == f"{module}::contextlib" or _shadows_contextlib(u)):
            return False
        if symbol == f"{module}::{owner}":
            outlines.append(u)
        if u is not manager and symbol in (
            manager.symbol,
            f"{module}::contextmanager",
            f"{module}::classmethod",
        ):
            return False
        names: dict[str, dict[int, str]] = {method: {}, "classmethod": {}}
        if u.start_line > manager.end_line:
            names[owner] = {}
        if _replaced(u, names, {method}):
            return False
        if _replaced(u, {"contextmanager": {}}, {"contextmanager"}) and call_bindings(
            u.path, u.body
        ).imports.get("contextmanager") != ("contextlib", "contextmanager"):
            return False
    return not outlines or _declares(manager, outlines, qualified=qualified)


def _competing_import(query: str, module: str, owner: str) -> bool:
    item = r"(?:[\w.]+|\*)(?:\s+as\s+\w+)?"
    for path, names in re.findall(
        rf"\b(?:from\s+([\w.]+)\s+)?import\b\s*\(?\s*({item}(?:\s*,\s*{item})*)", query
    ):
        for entry in names.split(","):
            parts = entry.split()
            name = parts[0].partition(".")[0]
            if name == "*" or (
                (parts[-1] if len(parts) > 1 else name) == owner
                and (not path or path not in (module, module.rpartition(".")[0]))
            ):
                return True
    return False


def _owner_rebound(query: str, module: str, owner: str) -> bool:
    """A setup can replace a class or a method before the block runs."""
    return bool(
        re.search(
            rf"\b{owner}\b\s*(?:\.\s*\w+\s*)?(?::[^;={{}}\n]{{0,160}})?[+*/|&^%@-]?=(?!=)"
            rf"|\b(?:as|del|class|def)\s+{owner}\b",
            query,
        )
    ) or _competing_import(query, module, owner)


def select_context_manager(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit], resolved: str
) -> tuple[tuple[int, ...], str] | None:
    """Require one resolved producer and an unambiguous use of its bound result."""
    if (
        len(query) > MAX_BODY_CHARS
        or len(ranked) + len(duplicates) > 3 * _POOL
        or not (match := re.search(r"(?<!async )\bwith\s+((\w+)\.(\w+))\s*\(", query))
    ):
        return None
    owner, method = match[2], match[3]
    pos = 0 if ranked[0].unit_id == resolved else 1
    manager = ranked[pos]
    module = manager.symbol.partition("::")[0]
    if (
        manager.unit_id != resolved
        or manager.symbol != f"{module}::{owner}::{method}"
        or (
            pos and (ranked[0].kind != "class_skeleton" or ranked[0].symbol != f"{module}::{owner}")
        )
        or _owner_rebound(query, module, owner)
        or not (parsed := decorator_call(query, match))
        or not (alias := re.match(r"\s+as\s+(\w+)\s*:", query[parsed[1] :]))
    ):
        return None
    handle = alias[1]
    use = re.compile(rf"(?<![\w.])({handle}\.(\w+))\s*\(").search(query, parsed[1] + alias.end())
    if (
        not use
        or not handle.isidentifier()
        or iskeyword(handle)
        or len(re.findall(rf"\b{handle}\b", query)) != 2
        or re.findall(r"\b(\w+)\s*\(", query) != [method, use[2]]
        or not (invocation := decorator_call(query, use))
        or not asks_for_behavior_source(query)
        or not _names_owner(ranked, duplicates, module, owner, query)
    ):
        return None
    rows = ranked + duplicates
    if (
        not (fn := _method(manager))
        or not (values := _arguments(fn, parsed[0], bound=True))
        or not (call := _yielded(fn))
        or not _available(manager, rows, qualified=isinstance(fn.decorator_list[1], ast.Attribute))
        or not isinstance(call.func, ast.Name)
        or (index := _constructor(rows, ranked, manager, call.func.id, use[2])) is None
        or not (init := _method(ranked[index]))
        or not (forwarded := _arguments(init, call, bound=True))
    ):
        return None
    bindings = binding_counts(ast.walk(fn))
    for selector, arg in forwarded.items():
        if not isinstance(arg, ast.Name) or bindings[arg.id] != 1:
            continue
        literal = values.get(arg.id)
        if (
            isinstance(literal, ast.Constant)
            and literal.value == use[2]
            and _installs(init, selector, use[2], invocation[0])
        ):
            # The setup names the inputs. Keep the actual requests for the page budget.
            subject = " ".join(s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?"))
            return ((pos, index), subject) if subject else None
    return None
