"""Match two live definitions when an imported initializer handles a named error."""

from __future__ import annotations

import ast
import sys
from collections.abc import Mapping
from typing import Any

from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_candidate_lines import _verified, verified_pair
from loom.file_catalog import _Declaration
from loom.file_linked_preview import Assessment
from loom.file_links import Link
from loom.file_local_calls import _top_level, _writes
from loom.file_lookups import _body
from loom.file_question_candidates import _leader
from loom.file_scoped_pairs import indexed_class, indexed_method
from loom.file_selection import LinkedPair, _file_match, _locations, _ordered_anchors
from loom.file_sources import _claimed, _digest
from loom.file_subjects import _module_path, _scope, _type_parameters, named_import
from loom.file_validators import _bindings, _member


def _shown(row: _Declaration, openings: dict[str, dict[str, Any]]) -> bool:
    hit = openings[row.path]
    return (
        hit["symbol"] == row.qualified
        and hit["kind"] == row.kind
        and (hit["start_line"], hit["end_line"]) == (row.start, row.end)
    )


def _visible_call(
    request: Assessment, openings: dict[str, dict[str, Any]]
) -> tuple[Link, _Declaration] | None:
    catalog = request.sources.catalog
    found = []
    for edge in catalog._links:
        caller, target = edge.caller, edge.target
        if (
            edge.kind == "calls"
            and target.kind == "class"
            and caller.path != target.path
            and caller.path in request.preview
            and target.path in request.preview
            and _top_level(caller)
            and _shown(caller, openings)
            and indexed_class(catalog, target.name) is target
            and (init := indexed_method(target, "__init__", catalog._owners.get("__init__", ())))
            and _shown(init, openings)
        ):
            found.append((edge, init))
    return found[0] if len(found) == 1 else None


def _handler_methods(
    module: ast.Module, cls: _Declaration, init: _Declaration, error: str
) -> set[str]:
    names = _bindings(module)
    member = _member(module, cls, init)
    if not member or names[cls.name] != 1 or names["*"] or cls.name in _scope(module).redirected:
        return set()
    owner, fn = member
    members = _bindings(owner)
    if (
        owner.bases
        or owner.keywords
        or members["__new__"]
        or _bindings(fn)[error]
        or error in _type_parameters(owner, fn)
    ):
        return set()
    for step in _body(fn):
        if not isinstance(step, ast.Try):
            continue
        for handler in step.handlers:
            catch = handler.type
            types = catch.elts if isinstance(catch, ast.Tuple) else [catch]
            if any(isinstance(t, ast.Name) and t.id == error for t in types):
                return {
                    method.name
                    for method in owner.body
                    if isinstance(method, ast.FunctionDef)
                    and not method.decorator_list
                    and members[method.name] == 1
                }
    return set()


def _unmodified(
    origin: ast.Module, destination: ast.Module, owner: str, methods: set[str]
) -> set[str]:
    # An assignment on the instance can hide the method even when the class
    # and its initializer match the indexed declarations exactly.
    changed = _writes(origin) | _writes(destination)
    changed |= {key.removeprefix(owner + "::") for key in changed}
    if changed.intersection(("*", "__new__", "__init__", "__getattribute__")):
        return set()
    return methods - changed


def _stores_result(fn: ast.FunctionDef, target: str, methods: set[str], words: set[bytes]) -> bool:
    bindings = _bindings(fn)
    if bindings[target] or (sys.version_info >= (3, 12) and fn.type_params):
        return False
    receiver = ""
    results: set[str] = set()
    for step in _body(fn):
        if isinstance(step, (ast.Return, ast.Raise)):
            break
        # Follow a result into a write in the same block or its own truth check.
        if isinstance(step, ast.If) and isinstance(step.test, ast.Name) and step.test.id in results:
            step = step.body[0]
        if not isinstance(step, ast.Assign) or len(step.targets) != 1:
            continue
        dest = step.targets[0]
        match step.value:
            case ast.Call(ast.Name(name)) if name == target:
                if receiver or not isinstance(dest, ast.Name) or bindings[dest.id] != 1:
                    return False
                receiver = dest.id
                continue
            case ast.Call(ast.Attribute(ast.Name(key), method)) if (
                key == receiver and method in methods
            ):
                if isinstance(dest, ast.Name) and bindings[dest.id] == 1:
                    results.add(dest.id)
                    continue
            case ast.Name(key) if key in results:
                pass
            case ast.BinOp(left, _, right) if any(
                isinstance(n, ast.Name) and n.id in results for n in (left, right)
            ):
                pass
            case _:
                continue
        field = dest.value if isinstance(dest, ast.Subscript) else dest
        if isinstance(field, ast.Attribute) and terms.terms(field.attr, _digest) & words:
            return True
    return False


def _calls(
    module: ast.Module, edge: Link, paths: set[str], methods: set[str], words: set[bytes]
) -> bool:
    caller, target = edge.caller, edge.target
    names = _bindings(module)
    if (
        names[caller.name] != 1
        or names[target.name] != 1
        or names["*"]
        or not _scope(module).redirected.isdisjoint((caller.name, target.name))
        or not named_import(module, caller.path, target.path, target.name, paths)
    ):
        return False
    return any(
        isinstance(fn, ast.FunctionDef)
        and fn.name == caller.name
        and (fn.lineno, fn.end_lineno) == (caller.start, caller.end)
        and not fn.decorator_list
        and _stores_result(fn, target.name, methods, words)
        for fn in module.body
    )


def suggest(
    request: Assessment, texts: Mapping[str, str], openings: dict[str, dict[str, Any]]
) -> LinkedPair | None:
    """Keep both endpoints in the preview and require separate evidence for each question."""
    query, sources, preview = request.query, request.sources, request.preview
    if not sources.catalog._links or query.count("?") != 2:
        return None
    anchors = _ordered_anchors(query)
    if len(anchors) != 1 or not (error := anchors[0]).isidentifier() or not error.isascii():
        return None
    # The one named operand must appear verbatim in the initializer's except clause.
    # Keep all other scope and intent checks for a two-question report.
    parts = passages.questions(query, preview_only=True)
    if (
        not parts
        or _ordered_anchors(parts[2]) != anchors
        or query.count(error) != 1
        or not passages.questions(query.replace(error, error.lower()))
        or _claimed(query, sources.catalog)
        or not (visible := _visible_call(request, openings))
    ):
        return None
    edge, init = visible
    caller, target = edge.caller, edge.target
    paths = caller.path, target.path
    observed, first, second = parts
    files = set(sources.catalog.source_paths)
    docs = sources._passage_docs
    pair = tuple(d for d in docs if d.path in paths)
    if (
        not _locations(query, paths)
        or _file_match(query, preview) not in ((), (caller.path,))
        or not all(_module_path(p, files) for p in paths)
        or not terms.observed_names(pair, observed, _digest)
        or not (a := _leader(request, first, second, observed))
        or not (b := _leader(request, second, first, observed))
        or (a.path, b.path) != paths
        or not (checked := verified_pair(paths, docs, texts, openings))
    ):
        return None
    other = tuple(path for path in preview if path not in paths)
    if other and not _verified(other, docs, texts, openings):
        return None
    words = terms.terms(passages.action_text(first), _digest) - terms.terms(second, _digest)
    try:
        destination = ast.parse(checked[target.path])
        methods = _handler_methods(destination, target, init, error)
        if not methods:
            return None
        origin = ast.parse(checked[caller.path])
        methods = _unmodified(origin, destination, target.name, methods)
        if methods and _calls(origin, edge, files, methods, words & a.code_terms):
            return LinkedPair(*paths, "indexed_call")
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    return None
