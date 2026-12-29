"""Compare a visible field assignment and a helper in an imported return expression."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom import file_claims, file_linked_preview, file_passages
from loom.file_candidate_lines import verified_pair
from loom.file_declaration_evidence import _subject, _supported
from loom.file_links import _DIRECTION
from loom.file_local_calls import _functions, _top_level
from loom.file_lookups import _body
from loom.file_passage_terms import _parts
from loom.file_selection import LinkedPair, _file_match, _locations, source_command
from loom.file_sources import _limit_request, _terms
from loom.file_subjects import named_import
from loom.file_validators import _bindings, _member

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration

_INDIRECT = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.Yield,
    ast.YieldFrom,
)


def _assignment(fn: ast.FunctionDef, report: str, left: set[str]) -> str:
    # Earlier paths can return without transforming the field. Follow only
    # the last two statements, with no intervening code or second use.
    match fn.body[-2:]:
        case [
            ast.Assign([ast.Name(local)], ast.Call(ast.Name(target), [arg], [])),
            ast.Assign([ast.Attribute(ast.Name("self"), field)], ast.Name(value)),
        ]:
            names = _bindings(fn)
            if (
                local == value
                and field in report.lower().split()
                and field in fn.name.split("_")
                and left.intersection(_parts(fn.name)) - set(_parts(field))
                and (
                    isinstance(arg, ast.Name)
                    or isinstance(arg, ast.Call)
                    and (
                        isinstance(arg.func, ast.Attribute)
                        and isinstance(arg.func.value, ast.Name)
                        or any(isinstance(n, ast.Name) for a in arg.args for n in ast.walk(a))
                    )
                )
                and names["self"] == 1
                and not names[target]
            ):
                return target
    return ""


def _input(fn: ast.FunctionDef) -> str:
    if any(n is not fn and isinstance(n, _INDIRECT) for n in ast.walk(fn)):
        return ""
    if any(isinstance(n, (ast.Return, ast.Raise)) for n in fn.body[:-1]):
        return ""
    match fn.args:
        case ast.arguments([], [ast.arg(name)], None, [], [], None, []):
            if _bindings(fn)[name] == 1:
                return name
    return ""


def _returns(fn: ast.FunctionDef, helper: str, left: set[str]) -> bool:
    # Only the ordinary return counts. An exception handler can supply a
    # different result, but a finally block could replace the return.
    body = _body(fn)
    for stmt in body[:-1]:
        match stmt:
            case ast.Assign([ast.Name()], ast.Constant()):
                continue
        return False
    if not body:
        return False
    last = body[-1]
    if isinstance(last, ast.Try):
        if last.orelse or last.finalbody or len(last.body) != 1:
            return False
        last = last.body[0]
    match last:
        case ast.Return(
            ast.Call(ast.Name(outer), [ast.Call(ast.Name(inner), [ast.Name(arg)], []), *rest], keys)
        ):
            bound = _bindings(fn)
            return (
                inner == helper
                and arg == _input(fn)
                and not bound[helper]
                and not bound[outer]
                and bool(left.intersection(_parts(outer)))
                and all(k.arg for k in keys)
                and all(
                    isinstance(v, (ast.Name, ast.Constant))
                    for v in (*rest, *(k.value for k in keys))
                )
            )
    return False


def _decision(fn: ast.FunctionDef, words: set[str]) -> bool:
    # A term shared by the observation and second question must appear
    # both in the helper's description and in its executable logic.
    words &= set(_parts(ast.get_docstring(fn, clean=False) or ""))
    if not words or not (param := _input(fn)):
        return False
    last = fn.body[-1]
    if not isinstance(last, ast.Return) or not isinstance(last.value, ast.Call):
        return False
    # Only credit a decision about the object that reaches the return.
    # A diagnostic in an unrelated branch can also repeat the docstring.
    names = _bindings(fn, namespace_only=True)
    values = {param}
    for step in fn.body[:-1]:
        match step:
            case ast.Assign([ast.Name(name)], ast.Call(ast.Attribute(ast.Name(obj), _), _, _)):
                if obj == param and names[name] == 1:
                    values.add(name)
    if not any(isinstance(a, ast.Name) and a.id in values for a in last.value.args):
        return False
    branch = supported = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Name):
            supported |= bool(words.intersection(_parts(node.id)))
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            branch = True
        if isinstance(node, ast.Raise):
            supported |= any(
                isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and bool(words.intersection(_parts(n.value)))
                for n in ast.walk(node)
            )
    return branch and supported


def _connected(
    request: file_linked_preview.Assessment,
    checked: dict[str, str],
    owner: _Declaration,
    caller: _Declaration,
    helper: _Declaration,
    parts: tuple[str, str, str],
) -> bool:
    a, b = caller.path, helper.path
    report, first, second = parts
    left, right = set(_parts(first)), set(_parts(second))
    left, right = left - right, right - left
    tree = ast.parse(checked[a])
    member = _member(tree, owner, caller)
    if not member or not (name := _assignment(member[1], report, left)):
        return False
    sources = request.sources
    targets = [
        e.target
        for e in sources.catalog._links
        if e.kind == "calls" and e.caller is caller and e.target.name == name
    ]
    bound = _bindings(tree)
    if (
        len(targets) != 1
        or targets[0].path != b
        or not _top_level(targets[0])
        or not _supported(sources, targets[0])
        or bound["*"]
        or bound[name] != 1
        or bound[owner.name] != 1
        or not named_import(tree, a, b, name, sources.catalog.source_paths)
    ):
        return False
    other = ast.parse(checked[b])
    rows = {r.qualified: r for r in (targets[0], helper)}
    functions = {r.name: f for r, f in _functions(b, other, rows)}
    return (
        len(functions) == 2
        and not _bindings(other)["*"]
        and _returns(functions[name], helper.name, left - set(_parts(caller.name)))
        and _decision(functions[helper.name], right & set(_parts(report)))
    )


def suggest(
    request: file_linked_preview.Assessment,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> LinkedPair | None:
    query, sources, preview = request.query, request.sources, request.preview
    catalog = sources.catalog
    if (
        not query.isascii()
        or "@" in query
        or source_command(query, catalog._owners) != query
        or not (parts := file_passages.actions(query))
        or not file_claims._names_target(catalog, query)
        or any(not part[1:].islower() for part in parts[1:])
        or not file_linked_preview._questions(query)
        or _DIRECTION.search(" ".join(parts[1:]))
        or _file_match(query, preview)
        or _limit_request(catalog, query) is not None
        or file_claims.recognized(catalog, query, _terms)
    ):
        return None
    # An observed value can include digits, and the field can be an
    # acronym. A second named declaration still makes the owner ambiguous.
    report = re.sub(
        r"\b(?:\d\w*|[A-Z]{2,})\b",
        lambda m: m[0] if m[0] in catalog._owners else m[0].lower(),
        parts[0],
    )
    owner = _subject(sources, report)
    if (
        not owner
        or owner.kind != "class"
        or owner.path not in preview
        or not _supported(sources, owner)
    ):
        return None
    members, helpers = [], []
    for path in preview:
        hit = openings[path]
        site = sources._declaration_sites.get(hit["symbol"])
        if not site:
            continue
        row = site.declaration
        if (
            row.path != path
            or hit["kind"] != row.kind
            or (hit["start_line"], hit["end_line"]) != (row.start, row.end)
        ):
            continue
        if row.qualified.rpartition("::")[0] == owner.qualified:
            members.append(row)
        elif _top_level(row):
            helpers.append(row)
    if len(members) != 1 or len(helpers) != 1:
        return None
    paths = members[0].path, helpers[0].path
    if not _locations(query, paths):
        return None
    checked = verified_pair(paths, sources._passage_docs, texts, openings)
    if not checked:
        return None
    try:
        if _connected(request, checked, owner, members[0], helpers[0], parts):
            return LinkedPair(*paths, "indexed_call")
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    return None
