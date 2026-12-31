"""Check a public wrapper that calls an imported function of the same name."""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Mapping
from itertools import pairwise
from typing import Any

from loom import file_claims, file_passages
from loom.file_candidate_lines import _verified, verified_pair
from loom.file_constructor_preview import _shown
from loom.file_declaration_evidence import can_verify
from loom.file_forwarded_defaults import _bind, _unique
from loom.file_linked_preview import Assessment
from loom.file_links import Link
from loom.file_local_calls import _functions, _top_level, _writes
from loom.file_lookups import _body
from loom.file_selection import (
    LinkedPair,
    _file_match,
    _locations,
    _ordered_anchors,
    _root,
    _spelling,
)
from loom.file_sources import _claimed, _limit_request, _roots, _terms
from loom.file_subjects import _module_path, _scope, absolute_import, named_import
from loom.file_validators import _bindings

_ROLE = r"(?:its|the) (?:helper|callee|wrapped function)\b"


def _request(request: Assessment) -> tuple[str, str, set[tuple[str, str]], set[str]] | None:
    query, catalog = request.query, request.sources.catalog
    if query.count("?") != 2 or not query.isascii() or "@" in query:
        return None
    anchors = _ordered_anchors(query)
    if len(anchors) != 1 or anchors[0].count(".") != 1 or query.count(anchors[0]) != 1:
        return None
    # Only the first question may name an owner. Keep the ordinary checks
    # on the report and the remaining prose, including restrictions on scope.
    name = anchors[0]
    plain = query.replace(name, "wrapper")
    parts = file_passages.questions(plain)
    first = query.partition("?")[0].rpartition(". ")[2]
    if (
        not parts
        or not re.search(
            rf"{file_passages.AUXILIARY} {re.escape(name)}(?:\(\))? .+\b{_ROLE}", first
        )
        or not re.search(rf"{file_passages.AUXILIARY} {_ROLE} ", parts[2], re.I)
        or _claimed(plain, catalog)
        or file_claims.recognized(catalog, query, _terms)
        or _limit_request(catalog, query) is not None
        or _file_match(query, request.preview)
    ):
        return None
    report, question, second = parts
    repeated = set(_roots(report)) & set(_roots(second))
    subject = {word for word in repeated - set(_roots(question)) if len(word) >= 4}
    package, leaf = name.split(".")
    if not subject or leaf.startswith("_"):
        return None
    # Exclude the qualified name and role before comparing adjacent option words.
    pieces = re.split(rf"{re.escape(name)}|{_ROLE}", first)
    phrases = {pair for piece in pieces for pair in pairwise(_spelling(piece))}
    return package, leaf, phrases, subject


def _visible(request: Assessment, name: str, openings: dict[str, dict[str, Any]]) -> Link | None:
    catalog = request.sources.catalog
    owners = catalog._owners.get(name, ())
    if len(owners) != 2 or not all(_top_level(d) and d.path in request.preview for d in owners):
        return None
    edges = [
        e for e in catalog._links if e.kind == "calls" and e.caller.name == e.target.name == name
    ]
    if len(edges) != 1 or not _shown(edges[0].target, openings):
        return None
    edge = edges[0]
    hit = openings[edge.caller.path]
    # Search can open on a slice of another function in the wrapper's file.
    rows = catalog._owners.get(hit["symbol"].rsplit("::", 1)[-1], ())
    for row in rows:
        if (
            row.path == edge.caller.path
            and row.qualified == hit["symbol"]
            and row.kind == hit["kind"] == "function"
            and row.start <= hit["start_line"] <= hit["end_line"] <= row.end
        ):
            return edge
    return None


def _operand(call: ast.Call, subject: set[str], hidden: set[str]) -> bool:
    # A compound noun can end in the type tested by the helper.
    match call:
        case ast.Call(ast.Name("isinstance" | "issubclass" as test), [_, kinds]):
            if test in hidden:
                return False
            types = kinds.elts if isinstance(kinds, ast.Tuple) else [kinds]
            return any(
                isinstance(kind, ast.Name)
                and kind.id not in hidden
                and len(kind.id) >= 4
                and any(word.endswith(_root(kind.id)) for word in subject)
                for kind in types
            )
    return any(
        isinstance(arg, ast.Name) and subject.intersection(_roots(arg.id)) for arg in call.args
    )


def _reads(
    module: ast.Module,
    helper: ast.FunctionDef,
    option: str,
    inputs: set[str],
    subject: set[str],
    writes: set[str],
) -> bool:
    """Check the helper's executable code, excluding its signature and documentation."""
    bound = _bindings(helper)
    scope = _scope(module)
    hidden = bound.keys() | _bindings(module).keys() | scope.redirected | writes
    names = set()
    matched = False
    for step in _body(helper):
        pending: list[ast.AST] = [step]
        while pending:
            node = pending.pop()
            # Local annotations and deferred type aliases cannot establish a runtime read.
            if sys.version_info >= (3, 12) and isinstance(node, ast.TypeAlias):
                continue
            if isinstance(node, ast.AnnAssign):
                if node.value is not None:
                    pending.append(node.value)
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                return False
            if isinstance(node, (ast.If, ast.IfExp, ast.While)) and isinstance(
                node.test, ast.Constant
            ):
                return False
            if isinstance(node, ast.BoolOp) and any(
                isinstance(v, ast.Constant) for v in node.values[:-1]
            ):
                return False
            if isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING":
                return False
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                names.add(node.id)
            if isinstance(node, ast.Call) and _operand(node, subject, hidden):
                matched = True
            pending.extend(ast.iter_child_nodes(node))
        if isinstance(step, (ast.Return, ast.Raise)):
            break
    return (
        matched
        and option in names
        and names.isdisjoint(scope.guards)
        and bound[option] == 1
        and any(bound[key] == 1 for key in names & inputs)
    )


def _connected(
    edge: Link,
    init: str,
    paths: set[str],
    texts: dict[str, str],
    phrases: set[tuple[str, str]],
    subject: set[str],
) -> bool:
    a, b, name = edge.caller.path, edge.target.path, edge.caller.name
    package, origin, destination = (ast.parse(texts[p]) for p in (init, a, b))
    if (
        not _unique(package, name)
        or not named_import(package, init, a, name, paths)
        or not _unique(destination, name)
    ):
        return False
    rows = {d.qualified: d for d in (edge.caller, edge.target)}
    wrapper = next((fn for _, fn in _functions(a, origin, rows)), None)
    helper = next((fn for _, fn in _functions(b, destination, rows)), None)
    if not wrapper or not helper:
        return False
    if sys.version_info >= (3, 12) and (wrapper.type_params or helper.type_params):
        return False
    match _body(wrapper):
        case [ast.Return(ast.Call(ast.Name(alias)) as call)]:
            pass
        case _:
            return False
    writes = {
        field
        for tree in (package, origin, destination)
        for field in _writes(tree, namespace_aliases=True)
    }
    if (
        _bindings(wrapper)[alias]
        or not _unique(origin, name, alias)
        or not named_import(origin, a, b, name, paths, alias=alias)
        or writes.intersection(("*", name, alias))
    ):
        return False
    bound = _bind(helper, call)
    params = {arg.arg for arg in ast.iter_child_nodes(wrapper.args) if isinstance(arg, ast.arg)}
    inputs = {k for k, v in bound.items() if isinstance(v, ast.Name) and v.id in params}
    fixed = {k for k, v in bound.items() if isinstance(v, ast.Constant)}
    if not inputs or inputs | fixed != bound.keys():
        return False
    options = [key for key in fixed if not phrases.isdisjoint(pairwise(_spelling(key)))]
    return len(options) == 1 and _reads(destination, helper, options[0], inputs, subject, writes)


def suggest(
    request: Assessment, texts: Mapping[str, str], openings: dict[str, dict[str, Any]]
) -> LinkedPair | None:
    sources = request.sources
    if (
        request.preview.keys() != openings.keys()
        or not (asked := _request(request))
        or not can_verify(sources.catalog)
    ):
        return None
    package, name, phrases, subject = asked
    if not (edge := _visible(request, name, openings)):
        return None
    paths = edge.caller.path, edge.target.path
    files = set(sources.catalog.source_paths)
    roots = {prefix + package + "/__init__.py" for prefix in ("", "src/")} & files
    if len(roots) != 1 or not _locations(request.query, paths):
        return None
    init = roots.pop()
    root = init.removesuffix("/__init__.py")
    # Importing a child module can overwrite the package attribute implicitly.
    child = f"{root}/{name}"
    if child + ".py" in files or any(path.startswith(child + "/") for path in files):
        return None
    docs = sources._passage_docs
    other = tuple(p for p in request.preview if p not in (*paths, init))
    if (
        not absolute_import(root.replace("/", "."), package, files)
        or not all(_module_path(path, files) for path in (*paths, init))
        or (other and not _verified(other, docs, texts, openings))
        or not (checked := verified_pair(paths, docs, texts, openings, package=init))
    ):
        return None
    try:
        if _connected(edge, init, files, checked, phrases, subject):
            return LinkedPair(*paths, "indexed_call")
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    return None
