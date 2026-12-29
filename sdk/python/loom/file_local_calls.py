"""Find sibling calls for source checks when a listing omits all requested links."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, Literal, NamedTuple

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


def _method(row: _Declaration, rows: Mapping[str, _Declaration]) -> bool:
    owner = rows.get(row.qualified.rpartition("::")[0])
    return bool(
        owner
        and owner.path == row.path
        and owner.kind == "class"
        and owner.qualified == owner.path[:-3].replace("/", ".") + "::" + owner.name
        and row.qualified == owner.qualified + "::" + row.name
        and owner.start < row.start <= row.end <= owner.end
    )


def probes(
    catalog: FileCatalog,
    *,
    caller_ok: Callable[[_Declaration], bool] | None = None,
    target_name: Callable[[str], bool] | None = None,
    unique: bool = True,
    scope: Literal["method", "function", "either"] = "either",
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
        if not (
            (scope != "method" and _top_level(caller))
            or (scope != "function" and _method(caller, rows))
        ):
            continue
        if caller.kind in ("method", "function") and (not caller_ok or caller_ok(caller)):
            for target in targets.get(_package(caller.path), ()):
                if caller.path != target.path:
                    yield Link(caller, target, "calls")


def _visible_items(tree: ast.Module) -> Iterator[ast.stmt]:
    """Check guarded imports and nested classes, excluding function bodies."""
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.stmt):
            yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(
                child
                for child in ast.iter_child_nodes(node)
                if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case))
            )


def _instances(tree: ast.Module) -> dict[ast.Name, str]:
    """Keep attributes on instances of different classes separate."""
    owners = {}
    for cls in _visible_items(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.decorator_list:
                continue
            args = fn.args.posonlyargs or fn.args.args
            if not args or _bindings(fn)[args[0].arg] != 1:
                continue
            for step in fn.body:
                for node in ast.walk(step):
                    if isinstance(node, ast.Name) and node.id == args[0].arg:
                        owners[node] = cls.name
    return owners


def _key(node: ast.expr) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else "*"


def _mutations(tree: ast.Module) -> Iterator[tuple[ast.expr | None, str]]:
    for node in ast.walk(tree):
        match node:
            case ast.Assign(_, value) | ast.AnnAssign(_, _, value) | ast.NamedExpr(_, value) if (
                value is not None
            ):
                # An alias of an object's dictionary can hide later writes.
                for owner, field in _mapping_writes(value, "*"):
                    if owner is not None:
                        yield owner, field
            case ast.Attribute(receiver, name, ast.Store() | ast.Del()):
                yield receiver, name
            case ast.Call(
                ast.Name("setattr" | "delattr")
                | ast.Attribute(_, "setattr" | "delattr")
                | ast.Attribute(ast.Name("object" | "type"), "__setattr__" | "__delattr__"),
                [receiver, key, *_],
            ):
                yield receiver, _key(key)
            case ast.Call(ast.Attribute(receiver, "__setattr__" | "__delattr__"), [key, *_]):
                yield receiver, _key(key)
            case ast.Subscript(mapping, item, ast.Store() | ast.Del()):
                yield from _mapping_writes(mapping, _key(item))
            case ast.Call(
                ast.Attribute(
                    mapping,
                    "update"
                    | "setdefault"
                    | "pop"
                    | "clear"
                    | "popitem"
                    | "__setitem__"
                    | "__delitem__"
                    | "__ior__",
                ),
                args,
            ):
                if isinstance(mapping, ast.Name) and mapping.id == "dict" and args:
                    mapping = args[0]
                yield from _mapping_writes(mapping, "*")


def _mapping_writes(mapping: ast.expr, field: str) -> Iterator[tuple[ast.expr | None, str]]:
    match mapping:
        case ast.Attribute(obj, "__dict__") | ast.Call(ast.Name("vars"), [obj]):
            yield obj, field
        case ast.Call(ast.Name("vars" | "globals" | "locals")):
            yield None, field
        case ast.Attribute(_, "modules"):
            yield None, "*"


def _writes(tree: ast.Module) -> set[str]:
    """Unknown writes through aliases affect the whole package, unless the receiver is local."""
    # A base class can choose a metaclass for its subclasses or be replaced outright.
    fields = {
        cls.name + "::*"
        for cls in _visible_items(tree)
        if isinstance(cls, ast.ClassDef)
        and (cls.keywords or cls.decorator_list or _bindings(cls)["__getattribute__"])
    }
    instances = _instances(tree)
    names = _bindings(tree)
    classes = {
        n.name
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        and not n.decorator_list
        and not n.keywords
        and names[n.name] == 1
    }
    for receiver, name in _mutations(tree):
        if name in ("__class__", "__dict__"):
            name = "*"
        if isinstance(receiver, ast.Attribute) and receiver.attr == "__class__":
            receiver = receiver.value
        if isinstance(receiver, ast.Name) and receiver in instances:
            fields.add(instances[receiver] + "::" + name)
        elif isinstance(receiver, ast.Name) and receiver.id in classes:
            fields.add(receiver.id + "::" + name)
        elif name == "*" and isinstance(receiver, (ast.Attribute, ast.Subscript)):
            # Updating a field on a child object does not replace the receiver's methods.
            base = receiver.value
            while isinstance(base, (ast.Subscript, ast.Attribute)):
                base = base.value
            if not isinstance(base, ast.Name) or base not in instances:
                fields.add("*")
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
            if row.kind == "function" and not node.decorator_list:
                yield row, node
        elif row.kind == "class" and not node.decorator_list and not node.keywords:
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    # Only the result checks for getters and static encoders handle decorators.
                    match method.decorator_list:
                        case [] | [ast.Name("property" | "staticmethod")]:
                            pass
                        case _:
                            continue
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


def _bases(
    tree: ast.Module, root: str, parents: dict[str, set[str]], providers: dict[str, set[str]]
) -> None:
    """Keep possible base names, including direct aliases, only to disqualify calls."""

    def remember(name: str, value: ast.expr) -> None:
        while isinstance(value, ast.Subscript):
            value = value.value
        if isinstance(value, (ast.Name, ast.Attribute)):
            target = value.id if isinstance(value, ast.Name) else value.attr
            parents.setdefault(name, set()).add(target)
        else:
            # Do not guess which class a factory or a conditional expression returns.
            parents.setdefault(name, set()).add("*")

    for node in _visible_items(tree):
        match node:
            case ast.ClassDef(name, bases):
                providers.setdefault(name, set()).add(root)
                for base in bases:
                    remember(name, base)
            case ast.ImportFrom(_, aliases):
                for alias in aliases:
                    if alias.asname:
                        parents.setdefault(alias.asname, set()).add(alias.name)
            case ast.Assign(targets, value):
                for item in targets:
                    if isinstance(item, ast.Name):
                        remember(item.id, value)
            case ast.AnnAssign(ast.Name(name), _, value) if value:
                remember(name, value)


class MethodScope(NamedTuple):
    parents: Mapping[str, set[str]]
    providers: Mapping[str, set[str]]
    packages: Mapping[str, set[str]]

    def replaced(self, link: Link, module: str = "") -> bool:
        """Either package can replace a helper or its caller during import."""
        names = {"*", link.target.name, module, *link.caller.qualified.split("::")[1:]}
        roots = {_package(link.caller.path), _package(link.target.path)}
        return any(not names.isdisjoint(self.packages[root]) for root in roots)

    def hidden(self, caller: _Declaration) -> bool:
        """An inherited initializer can hide a method on the new instance."""
        parts = caller.qualified.split("::")
        pending = [parts[1]] if len(parts) == 3 else []
        seen = set()
        budget = 128
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            roots = self.providers.get(name, ())
            bases = self.parents.get(name, ())
            budget -= 1 + len(roots) + len(bases)
            if name == "*" or budget < 0:
                return True
            # A decorated initializer or alias may hide the receiver. Check unresolved
            # writes in the packages defining the bases as well as class-specific ones.
            possible = {"*", caller.name, name + "::*", name + "::" + caller.name}
            if any(not possible.isdisjoint(self.packages[root]) for root in roots):
                return True
            pending.extend(bases)
        return False


def source_tree(path: str, sources: Mapping[str, str], trees: dict[str, ast.Module]) -> ast.Module:
    if path not in trees:
        trees[path] = ast.parse(sources[path])
    return trees[path]


def method_scope(sources: Mapping[str, str], trees: dict[str, ast.Module]) -> MethodScope | None:
    """Account for visible writes even when the catalog supplies the call link."""
    if sum(map(len, sources.values())) > 1024 * 1024:
        return None
    packages: dict[str, set[str]] = {}
    parents: dict[str, set[str]] = {}
    providers: dict[str, set[str]] = {}
    try:
        # An imported sibling can patch a helper without declaring any symbols.
        for path in sorted(sources):
            tree = source_tree(path, sources, trees)
            root = _package(path)
            packages.setdefault(root, set()).update(_writes(tree))
            _bases(tree, root, parents, providers)
        for root in packages:
            if root in sources:
                packages[root].update(_scope(trees[root]).redirected)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    return MethodScope(parents, providers, packages)


def candidates(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Link, ...]:
    """Only the downstream import and data-flow checks may use these candidates."""
    if not sources or not (rows := _rows(catalog)):
        return ()
    functions = {}
    targets = {}
    paths = {r.path for r in rows.values()}
    scope = method_scope(sources, trees)
    if scope is None:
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
        if scope.hidden(caller):
            continue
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
            if scope.replaced(link, module):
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
