"""Find sibling calls for source checks when a listing omits all requested links."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING

from loom.file_flow_roles import module_import, package_names
from loom.file_links import Link
from loom.file_subjects import _direct_import, _module_path
from loom.file_validators import _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


def possible(catalog: FileCatalog) -> bool:
    """Only the full, opted-in listing distinguishes omission from an empty result."""
    if not catalog._links_omitted or catalog._links:
        return False
    paths = set(catalog.source_paths)
    if not paths or any(not path.endswith(".py") for path in paths):
        return False
    if sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024:
        return False
    siblings = Counter(_package(p) for p in paths if p != _package(p))
    return any(root in paths and count >= 2 for root, count in siblings.items())


def _functions(
    path: str, tree: ast.Module, rows: Mapping[str, _Declaration]
) -> Iterator[tuple[_Declaration, ast.FunctionDef]]:
    module = path[:-3].replace("/", ".")
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            continue
        row = rows.get(module + "::" + node.name)
        if not row or row.path != path or (row.start, row.end) != (node.lineno, node.end_lineno):
            continue
        if isinstance(node, ast.FunctionDef):
            if row.kind == "function":
                yield row, node
        elif row.kind == "class":
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    child = rows.get(row.qualified + "::" + method.name)
                    if (
                        child
                        and child.kind in ("function", "method")
                        and child.path == path
                        and (child.start, child.end) == (method.lineno, method.end_lineno)
                    ):
                        yield child, method


def _calls(fn: ast.FunctionDef) -> Iterator[tuple[str, str]]:
    pending: list[ast.AST] = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            match node.func:
                case ast.Name(name):
                    yield "", name
                case ast.Attribute(ast.Name(module), name):
                    yield module, name
        pending.extend(ast.iter_child_nodes(node))


def candidates(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Link, ...]:
    """Only the downstream import and data-flow checks may use these candidates."""
    if not sources or not possible(catalog):
        return ()
    paths = set(sources)
    declarations = [d for group in catalog._owners.values() for d in group]
    counts = Counter(d.qualified for d in declarations)
    rows = {
        d.qualified: d for d in declarations if counts[d.qualified] == 1 and d.tier == "treesitter"
    }
    functions = {}
    targets = {}
    for path in sorted(paths):
        if path == _package(path) or _package(path) not in paths or not _module_path(path, paths):
            continue
        try:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return ()
        for row, fn in _functions(path, trees[path], rows):
            functions[row] = fn
            if row.qualified.count("::") == 1:
                # The module name can distinguish two sibling exports. A bare name cannot.
                root = _package(path)
                targets[root, path[:-3].rpartition("/")[2], row.name] = row
                if len(catalog._owners[row.name]) == 1:
                    targets[root, "", row.name] = row
    exports = cache(package_names)
    seen: set[tuple[Link, str]] = set()
    result = []
    for caller, body in functions.items():
        root = _package(caller.path)
        for module, name in _calls(body):
            target = targets.get((root, module, name))
            if not target or target.path == caller.path:
                continue
            link = Link(caller, target, "calls")
            if (link, module) in seen:
                continue
            seen.add((link, module))
            if len(seen) > 256:
                return ()
            tree = trees[caller.path]
            if module:
                if module_import(tree, link, sources) != module or {
                    module,
                    "*",
                    "__getattr__",
                } & exports(sources[root]):
                    continue
            elif not _direct_import(tree, link, sources):
                continue
            result.append(link)
    return tuple(result)
