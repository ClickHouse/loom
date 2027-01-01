"""Connect an assigned factory result to a method used as a decorator."""

from __future__ import annotations

import ast
import re
from collections.abc import Awaitable, Callable, Iterable
from itertools import islice

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.receiver_methods import _outline_source, _replaced
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.extract.py_member_reads import call_bindings
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit

VerifyFactory = Callable[
    [str, CodeUnit, CodeUnit | None, CodeUnit, tuple[CodeUnit, ...]], Awaitable[str | None]
]
_DISPATCH = {"__init__", "__new__", "__getattribute__", "__setattr__", "__bases__", "__class__"}

_DECORATOR = re.compile(r"(?<![\w.])@(\w+)\.(\w+)\b(?!\s*(?:\(|\.\w))")
_CALL = re.compile(r"\s*(\w+)\.(\w+)\s*\(")


def _factory_call(query: str, start: int) -> tuple[str, str] | None:
    match = _CALL.match(query, start)
    if not match:
        return None
    # A nested argument or a quoted parenthesis can close before the call.
    for close in islice(re.finditer(r"\)", query[match.end() :]), 16):
        end = match.end() + close.end()
        try:
            value = ast.parse(query[match.start(1) : end], mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            continue
        if not isinstance(value, ast.Call) or re.match(r"\s*(?:\.\w|[\[({+*/%&|^-])", query[end:]):
            return None
        return match[1], match[2]
    return None


def _request(query: str) -> tuple[str, str, str] | None:
    # The question helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search import function_question as question

    if (
        len(query) > 2048
        or not query.endswith("?")
        or query.count("@") != 1
        or "```" in query
        or "~~~" in query
        or not (target := _DECORATOR.search(query))
        or question._LOOKUP.search(re.sub(r"\b(?:I|we) declare(?= \w+ *=)", "", query, flags=re.I))
        or question._asks_for_its_callers(query)
        or asks_for_named_callers(query, target[2])
        or not asks_for_implementation(query)
        or not re.search(r"\b(?:which|how|what|why|when)\b", query, re.I)
    ):
        return None
    # The question may compare two calls with different keyword arguments.
    # Both must assign the same object name from the same factory.
    assigns = re.compile(rf"(?<![\w.]){re.escape(target[1])}\s*=(?!=)")
    matches = list(assigns.finditer(query))
    if not matches or matches[0].start() >= target.start() or len(matches) > 2:
        return None
    calls = [_factory_call(query, m.end()) for m in matches]
    if len(set(calls)) != 1 or not calls[0]:
        return None
    package, name = calls[0]
    return package, name, target[2]


def _production(unit: CodeUnit) -> bool:
    return (
        unit.kind == "function"
        and unit.path.endswith(".py")
        and not is_test_unit_path(unit.path)
        and not _noise_path(unit.path, prose=True)
        and not is_vendored(unit.path)
        and unit.symbol.partition("::")[0] == module_scope(unit.path)
    )


def _wildcard(unit: CodeUnit) -> bool:
    """A wildcard can replace a binding without spelling its name in this snippet."""
    if "*" not in unit.body or "import" not in unit.body:
        return False
    if unit.elided or len(unit.body) > MAX_BODY_CHARS:
        return True
    try:
        tree = ast.parse(unit.body)
    except (SyntaxError, ValueError, RecursionError):
        return True
    return any(isinstance(n, ast.alias) and n.name == "*" for n in ast.walk(tree))


def _imports(ranked: list[CodeUnit], path: str, target: str, name: str) -> bool:
    module = module_scope(target)
    owner = module.removeprefix("src.")
    allowed = {module, owner}
    if target.rpartition("/")[0] == path.rpartition("/")[0]:
        allowed.add("." + module.rpartition(".")[2])
    for unit in ranked:
        if unit.path not in (path, target) or unit.symbol:
            continue
        if _wildcard(unit):
            return False
        if unit.path != path or name not in unit.body:
            continue
        if len(unit.body) > MAX_BODY_CHARS or unit.elided:
            return False
        if not re.search(rf"\b{re.escape(name)}\b", unit.body):
            continue
        try:
            tree = ast.parse(unit.body)
        except (SyntaxError, ValueError, RecursionError):
            return False
        if not binding_counts(ast.walk(tree))[name] and not any(
            isinstance(item, ast.alias) and item.name == name for item in ast.walk(tree)
        ):
            continue
        binding = call_bindings(path, unit.body).imports.get(name)
        if not binding or binding[0] not in allowed or binding[1] != name:
            return False
    return True


def _joined(unit: CodeUnit, hidden: list[CodeUnit]) -> CodeUnit | None:
    name = bare_name(unit.symbol)
    pieces = [unit, *(v for v in hidden if (v.path, v.symbol) == (unit.path, unit.symbol))]
    if len(pieces) > 3 or len({p.unit_id for p in pieces if p.unit_id}) != len(pieces):
        return None
    pieces.sort(key=lambda u: u.start_line)
    lines: list[str] = []
    for i, part in enumerate(pieces):
        if (
            not _production(part)
            or not 0 < len(part.body) <= MAX_BODY_CHARS
            or part.elided
            or part.granularity != "unit"
            or part.start_line < 1
            or (
                i
                and (part.start_line != pieces[i - 1].end_line + 1 or not lines[-1].endswith("\n"))
            )
        ):
            return None
        if i and not part.body.startswith(continuation_prefix("#") + "def " + name + "("):
            return None
        source = retained_source_lines(
            dict(start_line=part.start_line, end_line=part.end_line, content=part.body)
        )
        if not source:
            return None
        lines.extend(source)
    return unit.model_copy(
        update={
            "body": "".join(lines),
            "start_line": pieces[0].start_line,
            "end_line": pieces[-1].end_line,
        }
    )


def _parse(unit: CodeUnit) -> ast.FunctionDef | None:
    name = bare_name(unit.symbol)
    fn = python_function(unit.body)
    if not isinstance(fn, ast.FunctionDef) or fn.name != name or fn.decorator_list:
        return None
    if any(
        namespace_access(n)
        or isinstance(n, (ast.Yield, ast.YieldFrom, ast.ClassDef, ast.Lambda, ast.AsyncFunctionDef))
        or (isinstance(n, ast.FunctionDef) and n is not fn)
        for n in ast.walk(fn)
    ):
        return None
    return fn


def _function(unit: CodeUnit, hidden: list[CodeUnit]) -> ast.FunctionDef | None:
    return _parse(joined) if (joined := _joined(unit, hidden)) else None


def _creates(fn: ast.FunctionDef, member: str) -> str:
    last = fn.body[-1]
    if (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Call)
        and isinstance(last.value.func, ast.Name)
        and sum(isinstance(x, ast.Return) for x in ast.walk(fn)) == 1
        and not binding_counts(ast.walk(fn))[last.value.func.id]
        and not writes_attribute(ast.walk(fn), _DISPATCH | {member})
    ):
        return last.value.func.id
    return ""


def _storage(fn: ast.FunctionDef) -> set[str] | None:
    params = [*fn.args.posonlyargs, *fn.args.args]
    if len(params) != 2 or params[0].arg != "self":
        return None
    value = params[1].arg
    last = fn.body[-1]
    bound = binding_counts(ast.walk(fn))
    if not (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Name)
        and last.value.id == value
        and bound["self"] == bound[value] == 1
    ):
        return None
    assigned = False
    calls = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        field = node.targets[0]
        if (
            not isinstance(field, ast.Attribute)
            or not isinstance(field.value, ast.Name)
            or field.value.id != "self"
        ):
            continue
        source = node.value
        if isinstance(source, ast.Name) and source.id == value:
            assigned = True
        if (
            isinstance(source, ast.Call)
            and isinstance(source.func, ast.Name)
            and not bound[source.func.id]
            and any(isinstance(arg, ast.Name) and arg.id == value for arg in source.args)
        ):
            assigned = True
            calls.add(source.func.id)
    return calls if assigned else None


def _one(ranked: list[CodeUnit], folder: str, qualified: str) -> int | None:
    candidates = [
        i
        for i, u in enumerate(ranked)
        if u.path.rpartition("/")[0] == folder
        and unnumbered(u.symbol).partition("::")[2] == qualified
        and _production(u)
    ]
    if len(candidates) == 1 and ranked[candidates[0]].symbol.partition("::")[2] == qualified:
        return candidates[0]
    return None


def _available(
    method: CodeUnit, ranked: list[CodeUnit], hidden: list[CodeUnit], *, check_module: bool
) -> bool:
    """A constructor or dispatch hook can hide the declared method."""
    scope, _, member = method.symbol.rpartition("::")
    if member.startswith("_") and "__" in member and not member.endswith("__"):
        return False
    hooks = {"__new__", "__getattribute__", "__setattr__"}
    constructors: list[CodeUnit] = []
    rows = [u for u in (*ranked, *hidden) if u.path == method.path]
    # For an export from another package the verifier checks the complete
    # module, including class bindings split across multiple snippets.
    if check_module:
        headers = {
            u.start_line: _outline_source(u).partition("\n")[0].strip()
            for u in rows
            if u.symbol == scope and len(u.body) <= MAX_BODY_CHARS
        }
        declarations = {scope.rpartition("::")[2]: headers}
        if any(_replaced(u, declarations, {member}) for u in rows):
            return False
    for row in rows:
        symbol = unnumbered(row.symbol)
        parent, _, name = symbol.rpartition("::")
        if symbol == scope:
            # A keyword in a nested initializer can share the method name.
            # A class binding appears at the method's own indentation.
            ident = re.escape(member)
            if (
                row.kind != "class_skeleton"
                or row.elided
                or len(row.body) > MAX_BODY_CHARS
                or not row.start_line < method.start_line <= method.end_line <= row.end_line
                or hooks.intersection(re.findall(r"\w+", row.body))
                or len(indents := re.findall(rf"(?m)^([ \t]+)def\s+{ident}\b", row.body)) != 1
                or re.search(rf"(?m)^{indents[0]}{ident}\s*[:=]", row.body)
            ):
                return False
        if parent != scope:
            continue
        if name in hooks:
            return False
        if name == "__init__":
            if symbol != row.symbol:
                return False
            constructors.append(row)
    if constructors:
        init = _function(constructors[0], constructors[1:])
        if not init or writes_attribute(ast.walk(init), {member}):
            return False
    return True


def _target_name(node: ast.AST) -> str:
    match node:
        case ast.Attribute(value=target) | ast.Call(args=[target, *_]):
            if isinstance(target, ast.Name):
                return target.id
            if isinstance(target, ast.Attribute):
                return target.attr
    return ""


def importer_overrides(texts: Iterable[tuple[str, str]], *units: CodeUnit) -> bool:
    """A module importing a factory can replace a helper in the defining module."""
    names = {name for u in units for name in u.symbol.split("::")[1:]}
    owner = units[-1].symbol.split("::")[-2]
    aliases: dict[str, set[str]] = {}
    hooks: list[tuple[str, ast.Module]] = []
    for path, text in texts:
        dispatch = any(n in text for n in _DISPATCH)
        if not dispatch and not any(n in text for n in names):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return True
        if writes_attribute(ast.walk(tree), names):
            return True
        aliases.setdefault(path, {owner}).update(
            alias.asname
            for stmt in ast.walk(tree)
            if isinstance(stmt, ast.ImportFrom)
            for alias in stmt.names
            if alias.name == owner and alias.asname
        )
        if dispatch:
            hooks.append((path, tree))
    # The file header can rank below a write to an imported alias.
    for path, tree in hooks:
        targets = (n for n in ast.walk(tree) if _target_name(n) in aliases[path])
        if writes_attribute(targets, _DISPATCH):
            return True
    return False


def _rebound(unit: CodeUnit, evidence: list[CodeUnit]) -> bool:
    name = bare_name(unit.symbol)
    return any(u.path == unit.path and _replaced(u, {name: {}}, {name}) for u in evidence)


def _composition(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    index: int,
    calls: set[str],
    helper: int | None,
) -> tuple[int, ...] | None:
    """A cycle contradicts the receiver. Missing support still leaves the decorator."""
    if len(calls) != 1:
        return ()
    path = ranked[index].path
    folder = path.rpartition("/")[0]
    compose = _one(ranked, folder, next(iter(calls)))
    if compose is None or ranked[compose].path != path:
        return ()
    if compose in (0, helper):
        return None
    fn = _function(ranked[compose], hidden)
    if not fn or not (cls := _creates(fn, "__call__")):
        return ()
    call = _one(ranked, folder, f"{cls}::__call__")
    if call == index:
        return None
    if (
        call is None
        or ranked[call].path != path
        or not _function(ranked[call], hidden)
        or _rebound(ranked[compose], [*ranked, *hidden])
        or not _available(ranked[call], ranked, hidden, check_module=True)
    ):
        return ()
    return compose, call


async def select_decorator(
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
    verify: VerifyFactory | None,
) -> tuple[int, ...]:
    """Rank existing method bodies. A return path supplies evidence of the receiver type."""
    if not ranked or not (request := _request(query)) or any(u.namespace for u in hidden):
        return ()
    package, factory, member = request
    root = ranked[0]
    folder = root.path.rpartition("/")[0]
    if (
        root.symbol.partition("::")[2] != factory
        or _one(ranked, folder, factory) != 0
        or not (definition := _joined(root, hidden))
        or not (fn := _parse(definition))
        or not (made := _creates(fn, member))
    ):
        return ()
    parent, sep, owner = folder.rpartition("/")
    entry = f"{parent}{sep}{package}/__init__.py"
    evidence = [*ranked, *hidden]
    if package == owner and (
        not _imports(evidence, entry, root.path, factory) or _rebound(root, evidence)
    ):
        return ()
    source = root
    forwarded = None
    # A public wrapper may forward to a single private factory.
    helper = _one(ranked, folder, made)
    if helper is not None:
        source = ranked[helper]
        if not helper or not _imports(evidence, root.path, source.path, made):
            return ()
        if (
            (package == owner and _rebound(source, evidence))
            or not (forwarded := _joined(source, hidden))
            or not (fn := _parse(forwarded))
            or not (made := _creates(fn, member))
        ):
            return ()
    # Apply the filename prior to the proposed source. A wrapper that
    # already leads the ranking can live in a generation module.
    if is_generated_file(source.path):
        return ()
    index = _one(ranked, folder, f"{made}::{member}")
    if (
        index is None
        or ranked[index].path != source.path
        or not (method := _joined(ranked[index], hidden))
        or not _available(method, ranked, hidden, check_module=package == owner)
        or not (fn := _parse(method))
    ):
        return ()
    calls = _storage(fn)
    if calls is None:
        return ()
    support = _composition(ranked, hidden, index, calls, helper)
    if support is None:
        return ()
    candidates = tuple(ranked[i] for i in support)
    if package == owner:
        importers = [
            (u.path, u.body)
            for u in evidence
            if u.path in {entry, root.path}
            and u.path != source.path
            and u.kind in {"file_header", "other"}
        ]
        if any(len(t) > MAX_BODY_CHARS for _, t in importers) or importer_overrides(
            importers, definition, source, method
        ):
            return ()
        if candidates and importer_overrides(importers, *candidates):
            return (index,)
    else:
        # A split import can omit the package name. Only the indexed export
        # chain can establish that a different package binds this factory.
        if not verify:
            return ()
        last = await verify(package, definition, forwarded, method, candidates)
        if not last:
            return ()
        if last == method.symbol:
            return (index,)
    return index, *support
