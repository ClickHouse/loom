"""Connect an assigned factory result to a method used as a decorator."""

from __future__ import annotations

import ast
import re
from itertools import islice

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.extract.py_member_reads import call_bindings
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit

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


def _listed_export(text: str, owner: str, name: str) -> bool:
    # A file header can end just after the opening parenthesis. Only use a
    # continuation made up entirely of names, followed by an import from the owner.
    names, close, rest = text.partition("\n)")
    return bool(
        close
        and all(re.fullmatch(r"[ \t]+\w+,\s*", line) for line in names.splitlines())
        and name in re.findall(r"\w+", names)
        and re.search(rf"(?m)^from {re.escape(owner)} import ", rest)
        and not re.search(rf"\b{re.escape(name)}\b", rest)
    )


def _imports(
    ranked: list[CodeUnit], path: str, target: str, name: str, *, required: bool = False
) -> bool:
    module = module_scope(target)
    owner = module.removeprefix("src.")
    allowed = {module, owner}
    if target.rpartition("/")[0] == path.rpartition("/")[0]:
        allowed.add("." + module.rpartition(".")[2])
    found = False
    for unit in ranked:
        if unit.path != path or unit.symbol or name not in unit.body:
            continue
        if len(unit.body) > MAX_BODY_CHARS or unit.elided:
            return False
        if not re.search(rf"\b{re.escape(name)}\b", unit.body):
            continue
        try:
            tree = ast.parse(unit.body)
        except (SyntaxError, ValueError, RecursionError):
            if required and unit.start_line > 1 and _listed_export(unit.body, owner, name):
                found = True
                continue
            return False
        if not binding_counts(ast.walk(tree))[name] and not any(
            isinstance(item, ast.alias) and item.name in {name, "*"} for item in ast.walk(tree)
        ):
            continue
        binding = call_bindings(path, unit.body).imports.get(name)
        if not binding or binding[0] not in allowed or binding[1] != name:
            return False
        found = True
    return found or not required


def _package(ranked: list[CodeUnit], package: str, name: str) -> bool:
    root = ranked[0]
    folder = root.path.rpartition("/")[0]
    if (
        not _production(root)
        or not root.symbol.endswith("::" + name)
        or root.symbol.count("::") != 1
    ):
        return False
    parent, sep, _ = folder.rpartition("/")
    entry = f"{parent}{sep}{package}/__init__.py"
    return _imports(ranked, entry, root.path, name, required=folder.rpartition("/")[2] != package)


def _function(unit: CodeUnit, hidden: list[CodeUnit]) -> ast.FunctionDef | None:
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
    fn = python_function("".join(lines))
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


def _creates(fn: ast.FunctionDef) -> str:
    last = fn.body[-1]
    if (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Call)
        and isinstance(last.value.func, ast.Name)
        and sum(isinstance(x, ast.Return) for x in ast.walk(fn)) == 1
        and not binding_counts(ast.walk(fn))[last.value.func.id]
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


def _available(method: CodeUnit, ranked: list[CodeUnit], hidden: list[CodeUnit]) -> bool:
    """A constructor or dispatch hook can hide the declared method."""
    scope, _, member = method.symbol.rpartition("::")
    if member.startswith("_") and "__" in member and not member.endswith("__"):
        return False
    hooks = {"__new__", "__getattribute__", "__setattr__"}
    constructor = False
    for row in (*ranked, *hidden):
        if row.path != method.path:
            continue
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
            init = _function(row, hidden)
            if constructor or not init or writes_attribute(ast.walk(init), {member}):
                return False
            constructor = True
    return True


def select_decorator(ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]) -> tuple[int, ...]:
    """Rank existing method bodies. A return path supplies evidence of the receiver type."""
    if not ranked or not (request := _request(query)):
        return ()
    package, factory, member = request
    root = ranked[0]
    folder = root.path.rpartition("/")[0]
    if not _package(ranked, package, factory) or _one(ranked, folder, factory) != 0:
        return ()
    if not (fn := _function(root, hidden)) or not (made := _creates(fn)):
        return ()
    source = root
    # A public wrapper may forward to a single private factory.
    helper = _one(ranked, folder, made)
    if helper is not None:
        source = ranked[helper]
        if not helper or not _imports(ranked, root.path, source.path, made):
            return ()
        if not (fn := _function(source, hidden)) or not (made := _creates(fn)):
            return ()
    # Apply the filename prior to the proposed source. A wrapper that
    # already leads the ranking can live in a generation module.
    if is_generated_file(source.path):
        return ()
    index = _one(ranked, folder, f"{made}::{member}")
    if (
        index is None
        or ranked[index].path != source.path
        or not _available(ranked[index], ranked, hidden)
        or not (fn := _function(ranked[index], hidden))
    ):
        return ()
    calls = _storage(fn)
    if calls is None:
        return ()
    if len(calls) == 1:
        compose = _one(ranked, folder, calls.pop())
        if compose is not None and compose in {0, helper}:
            return ()
        if (
            compose is not None
            and ranked[compose].path == source.path
            and (fn := _function(ranked[compose], hidden))
        ):
            cls = _creates(fn)
            call = _one(ranked, folder, f"{cls}::__call__") if cls else None
            if call == index:
                return ()
            if (
                call is not None
                and ranked[call].path == source.path
                and _function(ranked[call], hidden)
            ):
                return index, compose, call
    return (index,)
