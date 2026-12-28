"""Find sibling calls for source checks when a listing omits all requested links."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING

from loom.file_flow_roles import module_import, package_names
from loom.file_links import Link
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _bindings, _package

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


def _rows(catalog: FileCatalog) -> dict[str, _Declaration]:
    if not catalog._links_omitted or catalog._links:
        return {}
    paths = set(catalog.source_paths)
    if not paths or any(not path.endswith(".py") for path in paths):
        return {}
    if sum(m.size_bytes or 0 for m in catalog._modules) > 1024 * 1024:
        return {}
    eligible = {
        p for p in paths if p != _package(p) and _package(p) in paths and _module_path(p, paths)
    }
    declarations = [d for group in catalog._owners.values() for d in group]
    counts = Counter(d.qualified for d in declarations)
    rows = {
        d.qualified: d
        for d in declarations
        if d.path in eligible and counts[d.qualified] == 1 and d.tier == "treesitter"
    }
    # Bound preliminary name checks as well as parsing. No partial candidate lists.
    callers = Counter(_package(d.path) for d in rows.values() if d.kind in ("function", "method"))
    targets = Counter(_package(d.path) for d in rows.values() if _top_level(d))
    if not 0 < sum(n * targets[root] for root, n in callers.items()) <= 131072:
        return {}
    return rows


def _top_level(row: _Declaration) -> bool:
    return (
        row.kind == "function"
        and row.qualified == row.path[:-3].replace("/", ".") + "::" + row.name
    )


def probes(
    catalog: FileCatalog,
    *,
    caller_name: Callable[[str], bool] | None = None,
    target_name: Callable[[str], bool] | None = None,
    unique: bool = True,
    methods: bool = False,
) -> Iterator[Link]:
    """Check for plausible endpoints before asking the caller to read the checkout."""
    rows = _rows(catalog)
    targets: dict[str, list[_Declaration]] = {}
    for item in rows.values():
        if (
            _top_level(item)
            and (not unique or len(catalog._owners[item.name]) == 1)
            and (not target_name or target_name(item.name))
        ):
            targets.setdefault(_package(item.path), []).append(item)
    for caller in rows.values():
        if methods and caller.qualified.count("::") != 2:
            continue
        if caller.kind in ("method", "function") and (not caller_name or caller_name(caller.name)):
            for target in targets.get(_package(caller.path), ()):
                if caller.path != target.path:
                    yield Link(caller, target, "calls")


def _instances(tree: ast.Module) -> dict[ast.Name, str]:
    """Keep attributes on instances of different classes separate."""
    owners = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if (
                isinstance(fn, ast.FunctionDef)
                and fn.args.args
                and fn.args.args[0].arg == "self"
                and not fn.decorator_list
                and _bindings(fn)["self"] == 1
            ):
                for step in fn.body:
                    for node in ast.walk(step):
                        if isinstance(node, ast.Name) and node.id == "self":
                            owners[node] = cls.name
    return owners


def _writes(tree: ast.Module) -> set[str]:
    """Check attribute writes even through aliases or in package initialization code."""
    fields = set()
    instances = _instances(tree)
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(receiver, name, ast.Store() | ast.Del()):
                pass
            case ast.Call(
                ast.Name("setattr" | "delattr") | ast.Attribute(_, "setattr" | "delattr"),
                [receiver, ast.Constant(str() as name), *_],
            ):
                pass
            case ast.Call(
                ast.Name("setattr" | "delattr") | ast.Attribute(_, "setattr" | "delattr"),
                [base, *_],
            ):
                instance = base
                while isinstance(instance, (ast.Subscript, ast.Attribute)):
                    instance = instance.value
                if isinstance(instance, ast.Name) and instance in instances:
                    if base is instance:
                        fields.add(instances[instance] + "::*")
                else:
                    fields.add("*")
                continue
            case ast.Subscript(
                ast.Attribute(_, "__dict__" | "modules")
                | ast.Call(ast.Name("vars" | "globals" | "locals")),
                _,
                ast.Store() | ast.Del(),
            ):
                fields.add("*")
                continue
            case _:
                continue
        if isinstance(receiver, ast.Name) and receiver in instances:
            fields.add(instances[receiver] + "::" + name)
        else:
            fields.add(name)
    return fields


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
        elif row.kind == "class" and not node.decorator_list and not node.keywords:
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
    if not sources or not (rows := _rows(catalog)):
        return ()
    functions = {}
    targets = {}
    paths = {r.path for r in rows.values()}
    roots = {_package(p) for p in paths}
    packages: dict[str, set[str]] = {root: set() for root in roots}
    writes: dict[str, set[str]] = {}
    try:
        # An imported sibling can patch a helper without declaring any symbols.
        for path in sorted(p for p in sources if _package(p) in roots):
            if path not in trees:
                trees[path] = ast.parse(sources[path])
            writes[path] = _writes(trees[path])
            packages[_package(path)].update(writes[path] - {"*"})
        for root in roots:
            packages[root].update(_scope(trees[root]).redirected)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return ()
    for path in sorted(paths):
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
            protected = {
                "*",
                target.name,
                module,
                caller.qualified.partition("::")[2],
                *caller.qualified.split("::")[1:],
            }
            if caller.qualified.count("::") == 2:
                protected.add(caller.qualified.split("::")[1] + "::*")
            if not protected.isdisjoint(packages[root]) or any(
                "*" in writes[path] for path in (root, caller.path, target.path)
            ):
                continue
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
