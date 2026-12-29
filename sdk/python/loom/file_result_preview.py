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


def _uses(value: ast.expr, live: set[str]) -> bool:
    """Follow simple value arguments and method receivers, never the callee name."""
    match value:
        case ast.Name(key):
            return key in live
        case ast.Call(fn, args, []):
            return (
                isinstance(fn, ast.Attribute)
                and _uses(fn.value, live)
                or any(_uses(a, live) for a in args)
            )
        case ast.List(items) | ast.Tuple(items):
            return any(_uses(a, live) for a in items)
    return False


def _flow(steps: list[ast.stmt], live: set[str]) -> set[str]:
    """Keep only dependencies shared by all ordinary branches."""
    for step in steps:
        match step:
            case ast.If(body=body, orelse=other):
                live = _flow(body, live.copy()) & _flow(other, live.copy())
            case ast.Try(body=body, handlers=handlers, orelse=[], finalbody=[]) if all(
                isinstance(h.body[-1], ast.Raise) for h in handlers
            ):
                live = _flow(body, live)
            case ast.Assign([ast.Name(key)], value):
                if _uses(value, live):
                    live.add(key)
                else:
                    live.discard(key)
            case ast.Assign([ast.Tuple(items)], ast.Call() as value) if all(
                isinstance(item, ast.Name) for item in items
            ):
                # A decoder can supply several components in one call. A
                # literal tuple may instead mix the input with fixed values.
                keys = {item.id for item in items if isinstance(item, ast.Name)}
                if _uses(value, live):
                    live.update(keys)
                else:
                    live -= keys
            case ast.Expr() | ast.Return() | ast.Raise():
                pass
            case _:
                live.difference_update(
                    n.id
                    for n in ast.walk(step)
                    if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)
                )
    return live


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
                and any(a.arg == field for a in fn.args.args[1:])
                and not any(
                    isinstance(
                        n,
                        (
                            ast.NamedExpr,
                            ast.Global,
                            ast.Nonlocal,
                            ast.Import,
                            ast.ImportFrom,
                            *_INDIRECT,
                        ),
                    )
                    for step in fn.body
                    for n in ast.walk(step)
                )
                and _uses(arg, _flow(fn.body[:-2], {field}))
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
                and left
                <= set(_parts(outer))
                | set(_parts("apply use perform run final last pass step phase"))
                and all(k.arg for k in keys)
                and all(
                    isinstance(v, (ast.Name, ast.Constant))
                    for v in (*rest, *(k.value for k in keys))
                )
            )
    return False


def _final_writes(loop: ast.For, result: str) -> bool:
    # Each update must be a final guarded assignment in the loop. A
    # later write or a bulk replacement could erase the selection.
    indices = {n.id for n in ast.walk(loop.target) if isinstance(n, ast.Name)}
    endings = {loop.body[-1]}
    pending = list(endings)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.If):
            for body in (node.body, node.orelse):
                if body:
                    endings.add(body[-1])
                    pending.append(body[-1])
    writes = {
        end.targets[0] for end in endings if isinstance(end, ast.Assign) and len(end.targets) == 1
    }
    for step in ast.walk(loop):
        if (
            isinstance(step, ast.Attribute)
            and isinstance(step.value, ast.Name)
            and step.value.id == result
        ):
            return False
        if (
            isinstance(step, ast.Subscript)
            and isinstance(step.value, ast.Name)
            and step.value.id == result
            and not isinstance(step.ctx, ast.Load)
        ):
            if (
                not isinstance(step.slice, ast.Name)
                or step.slice.id not in indices
                or step not in writes
            ):
                return False
    return True


def _decision(fn: ast.FunctionDef, words: set[str], second: str) -> bool:
    # Require both an object and an action. An error message can refer to
    # the right item even when the user asks for a different transformation.
    clause = re.fullmatch(
        r"(?:what|which|how) (?:determines|decides|controls) which "
        r"([a-z]+) (?:are|is|get|gets) ([a-z]+)",
        second,
        re.I,
    )
    if not clause or not (param := _input(fn)):
        return False
    verbs = set(_parts(fn.name))
    if verbs & set(_parts("unquote unescape")):
        verbs.update(_parts("decode"))
    if not verbs.intersection(_parts(clause[2])):
        return False
    words &= set(_parts(clause[1])) & set(_parts(ast.get_docstring(fn, clean=False) or ""))
    if not words:
        return False
    # The conditional write must change a value used by the final return.
    match _body(fn):
        case [
            ast.Assign([ast.Name(collection)], ast.Call() as value),
            ast.For(orelse=[]) as loop,
            ast.Return(ast.Call(_, [ast.Name(result)], [])),
        ]:
            if (
                result != collection
                or not _uses(value, {param})
                or _bindings(fn, namespace_only=True)[result] != 1
                or not _uses(loop.iter, {result})
            ):
                return False
        case _:
            return False
    if not _final_writes(loop, result):
        return False
    branch = supported = False
    for node in ast.walk(fn):
        if isinstance(node, ast.Name):
            supported |= bool(words.intersection(_parts(node.id)))
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            for step in node.body:
                match step:
                    case ast.Assign([ast.Subscript(ast.Name(base), _)], _) if base == result:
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
        and _decision(functions[helper.name], right & set(_parts(report)), second)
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
