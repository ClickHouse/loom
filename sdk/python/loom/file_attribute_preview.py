"""Show a package attribute check alongside the helper its branch calls."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from types import ModuleType
from typing import Any

from loom.file_candidate_lines import _verified, verified_pair
from loom.file_declaration_evidence import can_verify
from loom.file_linked_preview import Assessment
from loom.file_links import Link
from loom.file_local_calls import _mutations
from loom.file_lookups import _body, _params
from loom.file_passages import _SEARCH_SCOPE, _limited
from loom.file_result_uses import _generator
from loom.file_selection import (
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _file_match,
    _locations,
    _ordered_anchors,
)
from loom.file_subjects import _module_path, _scope, absolute_import, named_import
from loom.file_validators import _bindings
from loom.pointers import _TEST_PATH

_Lines = tuple[tuple[str, tuple[int, ...]], ...]
_USES = re.compile(
    r"\b(?:called|invoked|referenced|used|usages?|references?|call sites?"
    r"|where (?:do|does|did) \w+ (?:call|invoke|use|reference))\b",
    re.I,
)
_FILE = re.compile(r"\b(?:which|what) (?:source )?(?:file|path)\b", re.I)
# These attributes can already exist before the package initializer runs.
_IMPLICIT = frozenset(dir(ModuleType)).union(
    "__name__ __file__ __loader__ __doc__ __spec__ __package__ __path__ __cached__ "
    "__builtins__ __dict__ __class__ __annotations__".split()
)


def _child(init: str, name: str, files: set[str]) -> bool:
    # Importing a submodule sets an attribute on its parent package.
    child = init.removesuffix("__init__.py") + name
    return child + ".py" in files or any(p.startswith(child + "/") for p in files)


def _caches(fn: ast.FunctionDef, guard: ast.If) -> frozenset[ast.expr]:
    # A getter can cache a different requested key and return from that arm.
    # That store cannot fall through to the inspected call.
    caches = set()
    for step in _body(fn):
        if step is guard:
            break
        if not isinstance(step, ast.If) or not isinstance(step.body[-1], ast.Return):
            continue
        for stmt in step.body[:-1]:
            match stmt:
                case ast.Assign([ast.Subscript(ast.Attribute(obj, "__dict__"), ast.Name(arg))]):
                    if arg == fn.args.args[0].arg:
                        caches.add(obj)
    return frozenset(caches)


def _replaced(
    tree: ast.Module, watched: set[str], caches: frozenset[ast.expr] = frozenset()
) -> bool:
    # Even a nested class can redirect its assignment to a module global.
    if watched & _scope(tree).redirected:
        return True
    # Qualified access to a namespace can also hand a writable mapping to an alias.
    if any(
        isinstance(n, ast.Attribute) and n.attr in ("globals", "locals", "vars")
        for n in ast.walk(tree)
    ):
        return True
    for receiver, name in _mutations(tree, namespace_aliases=True):
        if name in watched or name in ("__dict__", "__class__"):
            return True
        if name == "*" and receiver not in caches:
            return True
    return False


def _getter(tree: ast.Module, edge: Link) -> tuple[ast.FunctionDef, set[str]] | None:
    caller = edge.caller
    root = caller.path[:-3].replace("/", ".")
    for node in tree.body:
        if (
            not isinstance(node, ast.FunctionDef)
            or node.decorator_list
            or bool(getattr(node, "type_params", ()))
        ):
            continue
        if caller.qualified == root + "::__getattr__" and node.name == caller.name:
            return None if _generator(node) else (node, set())
        if caller.qualified != root + "::" + node.name + "::__getattr__" or _generator(node):
            continue
        # A nested name alone does not put the getter on the package.
        match _body(node):
            case [ast.FunctionDef(name="__getattr__") as fn, ast.Return(ast.Name("__getattr__"))]:
                for binding in tree.body:
                    match binding:
                        case ast.Assign([ast.Name("__getattr__")], ast.Call(ast.Name(factory))):
                            if factory == node.name and _bindings(tree)[factory] == 1:
                                return fn, set(_bindings(node))
    return None


def _site(fn: ast.FunctionDef, key: str) -> tuple[ast.If, ast.Call] | None:
    params = _params(fn)
    if (
        len(params) != 1
        or _bindings(fn)[params[0]] != 1
        or bool(getattr(fn, "type_params", ()))
        or any(isinstance(n, ast.Nonlocal) and params[0] in n.names for n in ast.walk(fn))
    ):
        return None
    found = None
    for step in _body(fn):
        if isinstance(step, (ast.Raise, ast.Return)):
            break
        if not isinstance(step, ast.If):
            continue
        match step.test:
            case ast.Compare(ast.Name(name), [ast.Eq()], [ast.Constant(value)]):
                if name == params[0] and value == key:
                    match step.body:
                        case [ast.Return(ast.Call() as call)] if found is None:
                            found = step, call
                        case _:
                            return None
    return found


def _target(
    edge: Link,
    call: ast.Call,
    tree: ast.Module,
    origin: ast.Module,
    hidden: set[str],
    files: set[str],
) -> ast.FunctionDef | None:
    target = edge.target
    module = target.path[:-3].replace("/", ".")
    container: ast.Module | ast.ClassDef = tree
    match call.func:
        case ast.Name(name) if name == target.name:
            imported = name
        case ast.Attribute(ast.Name(owner), method) if method == target.name:
            imported = owner
            classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
            if (
                len(classes) != 1
                or _bindings(tree)[owner] != 1
                or method in hidden
                or method in _bindings(tree)
                or method in _bindings(origin)
            ):
                return None
            container = classes[0]
            module += "::" + owner
        case _:
            return None
    if (
        target.qualified != module + "::" + target.name
        or imported in hidden
        or _child(edge.caller.path, imported, files)
        or _bindings(origin)[imported] != 1
        or not named_import(origin, edge.caller.path, target.path, imported, files)
        or _bindings(container)[target.name] != 1
    ):
        return None
    for node in container.body:
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == target.name
            and (node.lineno, node.end_lineno) == (target.start, target.end)
        ):
            return node
    return None


def _lines(text: str, *rows: int) -> tuple[int, ...]:
    lines = text.split("\n")
    values = [lines[n - 1].strip() for n in rows]
    if sum(len(v.encode()) for v in values) > 124 or any(
        not v.replace("\t", "").isprintable() for v in values
    ):
        return ()
    return tuple(sorted(set(rows)))


def _compare(edge: Link, key: str, checked: dict[str, str], files: set[str]) -> _Lines:
    a, b = checked[edge.caller.path], checked[edge.target.path]
    origin, target = ast.parse(a), ast.parse(b)
    names = _bindings(origin)
    if names[key] or names["__getattr__"] != 1 or names["*"] or _bindings(target)["*"]:
        return ()
    getter = _getter(origin, edge)
    if not getter:
        return ()
    fn, hidden = getter
    if (fn.lineno, fn.end_lineno) != (edge.caller.start, edge.caller.end):
        return ()
    site = _site(fn, key)
    if not site:
        return ()
    guard, call = site
    helper = _target(edge, call, target, origin, hidden | _bindings(fn).keys(), files)
    if (
        not helper
        or _generator(helper)
        or guard.test.end_lineno != guard.lineno
        or call.end_lineno != call.lineno
    ):
        return ()
    watched = {key, *edge.caller.qualified.split("::")[1:], *edge.target.qualified.split("::")[1:]}
    # A class body mangles private names even on a global or another class.
    if any(n.startswith("_") and "__" in n and not n.endswith("__") for n in watched):
        return ()
    if _replaced(origin, watched, _caches(fn, guard)) or _replaced(target, watched):
        return ()
    left = _lines(a, guard.lineno, call.lineno)
    right = _lines(b, helper.lineno)
    for step in _body(helper):
        if isinstance(step, (ast.Return, ast.Raise)):
            break
        if isinstance(step, ast.If):
            right = _lines(b, helper.lineno, step.lineno, step.body[0].lineno) or right
            break
    if left and right:
        return ((edge.caller.path, left), (edge.target.path, right))
    return ()


def suggest(
    request: Assessment, texts: Mapping[str, str], openings: dict[str, dict[str, Any]]
) -> _Lines:
    query, sources, preview = request.query, request.sources, request.preview
    catalog = sources.catalog
    if catalog._links_omitted or not query.isascii() or "." not in query or not query.endswith("?"):
        return ()
    anchors = _ordered_anchors(query)
    words = " ".join(query.replace("-", " ").split())
    if (
        len(anchors) != 1
        or query.count("?") > 2
        or any(c in query for c in ("/", "\\", "\x60"))
        or anchors[0].count(".") != 1
        or query.count(anchors[0]) != 1
        or _OTHER_INTENT.search(words)
        or _OTHER_OWNER.search(words)
        or _USES.search(words)
        or _FILE.search(words)
        or _ONE_LOCATION.search(words)
        or _SEARCH_SCOPE.search(query)
        or _limited(query)
        or _file_match(query, preview)
        or any(_TEST_PATH.search(p) for p in preview)
        or not can_verify(catalog)
    ):
        return ()
    package, key = anchors[0].split(".")
    if key in _IMPLICIT:
        return ()
    visible = set(catalog.source_paths)
    roots = {prefix + package + "/__init__.py" for prefix in ("", "src/")} & visible
    if len(roots) != 1:
        return ()
    init = roots.pop()
    root = init.removesuffix("/__init__.py")
    files = visible | catalog._excluded_python
    if (
        not absolute_import(root.replace("/", "."), package, files)
        or _child(init, key, files)
        or _child(init, "__getattr__", files)
    ):
        return ()
    edges = [
        e
        for e in catalog._links
        if e.kind == "calls" and e.caller.name == "__getattr__" and e.caller.path == init
    ]
    if len(edges) != 1:
        return ()
    edge = edges[0]
    paths = init, edge.target.path
    docs = sources._passage_docs
    other = tuple(p for p in preview if p not in paths)
    if (
        edge.target.path not in visible
        or not _locations(query, paths)
        or not all(_module_path(p, files) for p in paths)
        or (other and not _verified(other, docs, texts, openings))
        or not (checked := verified_pair(paths, docs, texts, openings))
    ):
        return ()
    try:
        return _compare(edge, key, checked, files)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return ()
