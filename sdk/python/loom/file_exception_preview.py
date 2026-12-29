"""Follow a verified exception handler from an open constructor preview."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from loom import file_claims, file_passages
from loom import file_declaration_evidence as declarations
from loom.file_candidate_lines import _verified
from loom.file_catalog import _Declaration
from loom.file_linked_preview import Assessment, _questions
from loom.file_links import Link
from loom.file_lookups import _body
from loom.file_scoped_pairs import indexed_class, indexed_method
from loom.file_selection import (
    LinkedPair,
    _file_match,
    _locations,
    _ordered_anchors,
    source_command,
)
from loom.file_sources import _FILE_BYTES, _digest, _limit_request, _terms
from loom.file_subjects import named_import
from loom.file_validators import _bindings, _member


class _Trace(NamedTuple):
    edge: Link
    caller: _Declaration
    error: _Declaration
    constructor: _Declaration
    field: str
    receiver: str


def _trace(request: Assessment) -> _Trace | None:
    query, sources = request.query, request.sources
    catalog = sources.catalog
    anchors = _ordered_anchors(query)
    if len(anchors) != 2 or anchors[1].count(".") != 1 or catalog._links_omitted:
        return None
    name, access = anchors
    field = access.partition(".")[2]
    parts = file_passages.actions(query)
    if not parts or not field.islower() or access not in parts[0]:
        return None
    report, first, second = parts
    operation = re.fullmatch(
        r"(?:where|how) does (?:the |an? |our |my )?(?:(?:sync|synchronous) )?([a-z]+)"
        r" (?:wraps?|surrounds?|encloses?) (?:the |an? )?([a-z]+) "
        r"(?:call|operation|invocation)$",
        first,
        re.I,
    )
    if (
        not operation
        or not re.search(r"\braise[sd]? " + re.escape(name) + r"\b", report)
        or not re.fullmatch(
            r"(?:where|how|when) (?:is|does) (?:the |an? )?"
            r"(?:(?:exception|error) (?:is |gets? )?(?:updated|populated|modified|enriched)"
            rf"|{re.escape(field)} (?:is )?(?:set|attached|assigned|added) to "
            r"(?:the )?(?:exception|error))"
            r"(?: (?:before|when|as) (?:it )?(?:escapes|propagates|is re-?raised))?$",
            second,
            re.I,
        )
        or re.search(r"\b(?:async|asynchronous|instead|except|never|only|not|or)\b", query, re.I)
    ):
        return None
    # A report can describe the omitted argument. Remove only that occurrence
    # for the scope check. The constructor must accept this exact omission.
    phrase = re.search(
        re.escape(name) + r"( without an? " + re.escape(field) + r")(?=[,.])", report
    )
    checked = query[: phrase.start(1)] + query[phrase.end(1) :] if phrase else query
    if (
        not _questions(checked)
        or _file_match(query, request.preview)
        or source_command(query, catalog._owners) != query
        or _limit_request(catalog, query) is not None
        or file_claims.recognized(catalog, query, _terms)
        or not (named := declarations.named_question(sources, checked))
    ):
        return None
    error = named[0]
    if error != indexed_class(catalog, name) or error.path not in request.preview:
        return None
    init = indexed_method(error, "__init__", catalog._owners.get("__init__", ()))
    if not init or request.preview[error.path] != init.qualified.replace("::", "."):
        return None
    actor, receiver = operation[1].lower(), operation[2].lower()
    matches = []
    for edge in catalog._links:
        row, target = edge.caller, edge.target
        owner = row.qualified.split("::")[-2] if row.qualified.count("::") == 2 else ""
        if (
            edge.kind != "calls"
            or target.path != error.path
            or row.path == error.path
            or owner.lower() != actor
            or target.kind != "function"
            or target.qualified.count("::") != 1
            or catalog._owners.get(target.name) != (target,)
            or not (cls := indexed_class(catalog, owner))
            or indexed_method(cls, row.name, catalog._owners[row.name]) != row
        ):
            continue
        matches.append(_Trace(edge, cls, error, init, field, receiver))
    if len(matches) != 1:
        return None
    result = matches[0]
    caller, target = result.edge.caller, result.edge.target
    if (
        not _locations(checked, (caller.path, target.path))
        or not all(declarations._supported(sources, r) for r in (error, init, caller, target))
        or _digest(target.name) not in sources._declaration_sites[caller.qualified].calls
    ):
        return None
    return result


def _optional(fn: ast.FunctionDef, field: str) -> bool:
    params = fn.args
    positional = [*params.posonlyargs, *params.args]
    defaults = zip(
        positional[len(positional) - len(params.defaults) :] + params.kwonlyargs,
        [*params.defaults, *params.kw_defaults],
        strict=True,
    )
    return any(
        arg.arg == field and isinstance(value, ast.Constant) and value.value is None
        for arg, value in defaults
    )


def _handler(tree: ast.Module, trace: _Trace) -> bool:
    target = trace.edge.target
    constructor = _member(tree, trace.error, trace.constructor)
    bound = _bindings(tree, namespace_only=True)
    if (
        bound["*"]
        or any(bound[k] != 1 for k in ("contextlib", trace.error.name, target.name))
        or not any(
            isinstance(s, ast.Import)
            and any(a.name == "contextlib" and not a.asname for a in s.names)
            for s in tree.body
        )
        or not constructor
        or not _optional(constructor[1], trace.field)
    ):
        return False
    fn = next(
        (s for s in tree.body if isinstance(s, ast.FunctionDef) and s.name == target.name), None
    )
    if (
        not fn
        or (fn.lineno, fn.end_lineno) != (target.start, target.end)
        or _bindings(fn)[trace.error.name]
        or not _optional(fn, trace.field)
        or [ast.unparse(d) for d in fn.decorator_list] != ["contextlib.contextmanager"]
        or fn.args.posonlyargs
        or fn.args.vararg
        or fn.args.kwarg
        or len(fn.args.args) + len(fn.args.kwonlyargs) != 1
    ):
        return False
    match _body(fn):
        case [
            ast.Try(
                body=[ast.Expr(value=ast.Yield(value=None))],
                handlers=[handler],
                orelse=[],
                finalbody=[],
            )
        ]:
            return _writes(handler, trace)
    return False


def _writes(handler: ast.ExceptHandler, trace: _Trace) -> bool:
    name = handler.name
    field = trace.field
    if (
        not name
        or name == field
        or not isinstance(handler.type, ast.Name)
        or handler.type.id != trace.error.name
    ):
        return False
    # Match the entire guard. An alternative assignment or a replacement
    # exception would make this the wrong pair to inspect.
    match handler.body:
        case [ast.If(test=test, body=[write], orelse=[]), ast.Raise(exc=raised, cause=None)]:
            return (
                ast.unparse(test) == f"{field} is not None"
                and ast.unparse(write) == f"{name}.{field} = {field}"
                and (raised is None or isinstance(raised, ast.Name) and raised.id == name)
            )
    return False


def _member_guard(predicate: ast.Call, field: str) -> bool:
    if not isinstance(predicate.func, ast.Name) or predicate.keywords:
        return False
    args = predicate.args
    if not (
        len(args) == 1
        or (len(args) == 2 and predicate.func.id == "isinstance" and isinstance(args[1], ast.Name))
    ):
        return False
    return (
        isinstance(args[0], ast.Attribute)
        and isinstance(args[0].value, ast.Name)
        and args[0].value.id == field
    )


def _ready(fn: ast.FunctionDef, stop: ast.With, receiver: str, field: str) -> bool:
    """Require a bound receiver and a path that can still pass a value."""
    ready = any(arg.arg == receiver for arg in fn.args.args[1:])
    for step in _body(fn):
        if step is stop:
            return ready
        match step:
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.Call() as call):
                # A local may hold the receiver, but never an alias or a
                # condition derived from the argument being passed.
                if (
                    any(
                        not isinstance(arg, ast.Attribute)
                        or not isinstance(arg.value, ast.Name)
                        or arg.value.id != field
                        for arg in call.args
                    )
                    or call.keywords
                ):
                    return False
                ready |= name == receiver
            case ast.If(
                test=ast.UnaryOp(op=ast.Not(), operand=ast.Call() as predicate),
                body=[ast.Raise()],
                orelse=[],
            ):
                # A predicate may reject a bad member of the argument.
                # An arbitrary early exit may leave only None for the handler.
                if not _member_guard(predicate, field):
                    return False
            case _:
                return False
    return False


def _wrapped(tree: ast.Module, trace: _Trace, paths: tuple[str, ...]) -> bool:
    row, target = trace.edge.caller, trace.edge.target
    managed = _member(tree, trace.caller, row)
    bound = _bindings(tree, namespace_only=True)
    if (
        not managed
        or bound["*"]
        or bound[trace.caller.name] != 1
        or bound[target.name] != 1
        or not named_import(tree, row.path, target.path, target.name, paths)
    ):
        return False
    fn = managed[1]
    uses = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == target.name]
    names = _bindings(fn, namespace_only=True)
    if (
        len(uses) != 1
        or names[target.name]
        or names[trace.field] != 1
        or not any(a.arg == trace.field for a in fn.args.args[1:])
    ):
        return False
    field = trace.field
    receiver = trace.receiver
    if receiver == field or names[receiver] != 1:
        return False
    for stmt in fn.body:
        match stmt:
            case ast.With(
                items=[ast.withitem(context_expr=guard, optional_vars=None)],
                body=[ast.Assign(value=call)],
            ):
                if ast.unparse(guard) != f"{target.name}({field}={field})":
                    continue
                match call:
                    case ast.Call(
                        func=ast.Attribute(value=ast.Name(id=obj)),
                        args=[ast.Name(id=arg)],
                        keywords=[],
                    ):
                        return (
                            obj == receiver and arg == field and _ready(fn, stmt, receiver, field)
                        )
    return False


def suggest(
    request: Assessment, texts: Mapping[str, str], openings: dict[str, dict[str, Any]]
) -> LinkedPair | None:
    """Check a direct import and a guarded write before suggesting a caller outside the preview."""
    if not re.search(r"\braise[sd]? ", request.query) or not (trace := _trace(request)):
        return None
    init = trace.constructor
    hit = openings[init.path]
    if hit["kind"] != "function" or (hit["start_line"], hit["end_line"]) != (init.start, init.end):
        return None
    sources = request.sources
    paths = trace.edge.caller.path, trace.edge.target.path
    checked = _verified(paths, sources._passage_docs, texts, openings)
    if (
        not checked
        or sum(len(s.encode()) for s in checked.values()) > _FILE_BYTES
        or any("\r" in s.replace("\r\n", "") for s in checked.values())
    ):
        return None
    try:
        if _handler(ast.parse(checked[paths[1]]), trace) and _wrapped(
            ast.parse(checked[paths[0]]), trace, sources.catalog.source_paths
        ):
            return LinkedPair(*paths, "indexed_call")
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None
    return None
