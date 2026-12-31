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


def _mutations(
    tree: ast.Module, *, namespace_aliases: bool = False
) -> Iterator[tuple[ast.expr | None, str]]:
    for node in ast.walk(tree):
        match node:
            case ast.Assign(_, value) | ast.AnnAssign(_, _, value) | ast.NamedExpr(_, value) if (
                value is not None
            ):
                # An alias of an object or namespace dictionary can hide later writes.
                for owner, field in _mapping_writes(value, "*", unpack=namespace_aliases):
                    if owner is not None or namespace_aliases:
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


def _mapping_writes(
    mapping: ast.expr, field: str, *, unpack: bool = False
) -> Iterator[tuple[ast.expr | None, str]]:
    match mapping:
        # Unpacking a sequence can expose a namespace. A call that reads it need not.
        case ast.Tuple(elts) | ast.List(elts) if unpack:
            for elt in elts:
                yield from _mapping_writes(elt, field, unpack=True)
        case ast.Starred(value) if unpack:
            yield from _mapping_writes(value, field, unpack=True)
        case ast.Attribute(obj, "__dict__") | ast.Call(ast.Name("vars"), [obj]):
            yield obj, field
        case ast.Call(ast.Name("vars" | "globals" | "locals")):
            yield None, field
        case ast.Attribute(_, "modules"):
            yield None, "*"


# The dynamic writes recognized by _mutations can hide any name, even one
# absent from the source. Python also normalizes non-ASCII identifiers.
_DYNAMIC_WRITES = frozenset(
    "setattr delattr __class__ __dict__ vars globals locals modules".split()
)


def _writes(
    tree: ast.Module,
    *,
    source: str | None = None,
    watched: frozenset[str] = frozenset(),
    namespace_aliases: bool = False,
) -> set[str]:
    """Unknown writes through aliases affect the whole package, unless the receiver is local."""
    # A base class can choose a metaclass for its subclasses or be replaced outright.
    fields = {
        cls.name + "::*"
        for cls in _visible_items(tree)
        if isinstance(cls, ast.ClassDef)
        and (cls.keywords or cls.decorator_list or _bindings(cls)["__getattribute__"])
    }
    if (
        watched
        and source is not None
        and source.isascii()
        and not any(n in source for n in watched | _DYNAMIC_WRITES)
    ):
        return fields
    instances = None
    names = _bindings(tree)
    classes = {
        n.name
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        and not n.decorator_list
        and not n.keywords
        and names[n.name] == 1
    }
    for receiver, name in _mutations(tree, namespace_aliases=namespace_aliases):
        if name in ("__class__", "__dict__"):
            name = "*"
        # Keep wildcards and qualified dictionary keys as well as exact names.
        if watched and name.isidentifier() and name not in watched:
            continue
        if instances is None:
            instances = _instances(tree)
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


def _dynamic_receivers(fn: ast.FunctionDef, *, method: bool) -> Iterator[ast.Name]:
    nodes = [n for stmt in fn.body for n in ast.walk(stmt)]
    nested = (
        ast.ClassDef,
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.Lambda,
        ast.Global,
        ast.Nonlocal,
    )
    if any(isinstance(n, nested) for n in nodes):
        return
    args = fn.args.posonlyargs + fn.args.args
    if not args or (method and (fn.name != "__get__" or len(args) != 3)):
        return
    writes = _bindings(fn)
    names = {arg.arg for arg in args[: len(args) - len(fn.args.defaults)] if writes[arg.arg] == 1}

    def dynamic(key: ast.expr) -> bool:
        return isinstance(key, ast.Attribute) or isinstance(key, ast.Name) and key.id in names

    # A cached dictionary must have just one use, a dynamically keyed store.
    uses = Counter(n.id for n in nodes if isinstance(n, ast.Name))
    stores = {
        n.value.id
        for n in nodes
        if isinstance(n, ast.Subscript)
        and isinstance(n.ctx, ast.Store)
        and isinstance(n.value, ast.Name)
        and isinstance(n.slice, ast.Attribute)
        and isinstance(n.slice.value, ast.Name)
        and n.slice.value.id == args[0].arg
    }
    for node in nodes:
        match node:
            case ast.Call(
                ast.Name("setattr") | ast.Attribute(ast.Name("object"), "__setattr__"),
                [ast.Name() as receiver, key, _],
                [],
            ) if (
                not method and receiver.id == args[0].arg and receiver.id in names and dynamic(key)
            ):
                yield receiver
            case ast.Assign([ast.Name(alias)], ast.Attribute(ast.Name() as receiver, "__dict__")):
                if (
                    method
                    and receiver.id == args[1].arg
                    and receiver.id in names
                    and uses[alias] == 2
                    and alias in stores
                ):
                    yield receiver


def _parameter_writes(tree: ast.Module, references: Counter[str]) -> bool:
    """Keep the package veto unless every unknown write is through an unchanged argument."""
    unknown: set[ast.Name] = set()
    for owner, field in _mutations(tree):
        if field in ("__dict__", "__class__"):
            return False
        if field == "*":
            if not isinstance(owner, ast.Name):
                return False
            unknown.add(owner)
    # Only a direct method installation on an argument can account for a reference.
    installed: Counter[str] = Counter()
    for installer in tree.body:
        if not isinstance(installer, ast.FunctionDef) or installer.decorator_list:
            continue
        args = installer.args.posonlyargs + installer.args.args
        if len(args) != 1 or installer.args.defaults or _bindings(installer)[args[0].arg] != 1:
            continue
        for stmt in installer.body:
            match stmt:
                case ast.Assign([ast.Attribute(ast.Name(obj), field)], ast.Name(name)) if (
                    obj == args[0].arg and not references[field]
                ):
                    installed[name] += 1
    direct = set(tree.body)
    for fn in _visible_items(tree):
        if (
            isinstance(fn, ast.FunctionDef)
            and not fn.decorator_list
            and references[fn.name] == installed[fn.name]
        ):
            unknown.difference_update(_dynamic_receivers(fn, method=fn not in direct))
    return not unknown


_DYNAMIC = frozenset(
    "exec eval globals locals vars getattr modules import_module __path__ __builtins__ "
    "__dict__ __import__ __getattr__ __getattribute__ __package__ __loader__ meta_path "
    "path_hooks load_module exec_module run_module run_path "
    "find_spec spec_from_file_location resolve_name locate".split()
)


def _imports(tree: ast.Module, roots: set[str], writers: set[str]) -> set[str] | None:
    """Follow explicit sibling imports only. An absolute local import needs a search path."""
    siblings: set[str] = set()
    modules: set[str] = set()
    qualified: set[ast.Name] = set()
    values: set[str] = set()
    external: set[ast.Name] = set()
    for node in ast.walk(tree):
        # Import aliases, definitions, handlers and patterns may all rebind __import__.
        if getattr(node, "name", None) in _DYNAMIC:
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            qualified.add(node.value)
        if isinstance(node, ast.Name) and node not in qualified:
            values.add(node.id)
        match node:
            case ast.ImportFrom(module, names, level):
                if any(a.name == "*" for a in names):
                    return None
                if not level:
                    if not module or module.partition(".")[0] in roots:
                        return None
                elif level != 1 or (module and "." in module):
                    return None
                elif module:
                    siblings.add(module)
                else:
                    siblings.update(a.name for a in names)
                    modules.update(a.asname or a.name for a in names)
            case ast.Import(names):
                if any(a.name.partition(".")[0] in roots for a in names):
                    return None
            case ast.Call(ast.Name("__import__") as fn, [ast.Constant(str(name))], []):
                if name.isidentifier() and name not in roots:
                    external.add(fn)
            case ast.Name("__import__") if node in external:
                continue
            case ast.Constant(str(value)):
                path = value.lstrip("./").replace("/", ".").replace(":", ".")
                root, dot, _ = path.partition(".")
                if root in writers or (dot and root in roots):
                    return None
            case (
                ast.Attribute(ast.Name("sys"), "path") | ast.alias("sys", str()) | ast.alias("path")
            ):
                return None
            case ast.alias(_, alias) | ast.MatchMapping(rest=alias) if alias in _DYNAMIC:
                return None
            case ast.Name(name) | ast.Attribute(_, name) | ast.arg(name) if name in _DYNAMIC:
                return None
    # A sibling passed as a value can be patched even without an explicit import.
    return siblings if modules.isdisjoint(values) else None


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
    unknown: Mapping[str, set[str]]

    def replaced(
        self, link: Link, module: str = "", *, isolated: Callable[[Link], bool] | None = None
    ) -> bool:
        """Either package can replace a helper or its caller during import."""
        names = {link.target.name, module, *link.caller.qualified.split("::")[1:]}
        roots = {_package(link.caller.path), _package(link.target.path)}
        if any(not names.isdisjoint(self.packages[root]) for root in roots):
            return True
        return any(root in self.unknown for root in roots) and not (
            module and isolated and _top_level(link.caller) and isolated(link)
        )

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


def method_scope(
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    *,
    watched: frozenset[str] = frozenset(),
) -> MethodScope | None:
    """Account for writes to the specified names, or to every name for an open search."""
    if sum(map(len, sources.values())) > 1024 * 1024:
        return None
    packages: dict[str, set[str]] = {}
    unknown: dict[str, set[str]] = {}
    parents: dict[str, set[str]] = {}
    providers: dict[str, set[str]] = {}
    try:
        # An imported sibling can patch a helper without declaring any symbols.
        for path in sorted(sources):
            tree = source_tree(path, sources, trees)
            root = _package(path)
            writes = _writes(tree, source=sources[path], watched=watched)
            packages.setdefault(root, set()).update(writes)
            if "*" in writes:
                unknown.setdefault(root, set()).add(path)
            _bases(tree, root, parents, providers)
        for root in packages:
            if root in sources:
                packages[root].update(_scope(trees[root]).redirected)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return None
    return MethodScope(parents, providers, packages, unknown)


def _isolated_calls(
    scope: MethodScope, trees: Mapping[str, ast.Module], paths: set[str]
) -> Callable[[Link], bool]:
    """Check the package initializer and both ends of a qualified sibling call."""
    roots = {
        name.partition("/")[0].removesuffix(".py")
        for path in paths
        for name in (path, path.removeprefix("src/"))
    }

    @cache
    def references() -> Counter[str]:
        """An entry point outside the import closure can invoke a writer before either call."""
        names: Counter[str] = Counter()
        for path in paths:
            for node in ast.walk(trees[path]):
                match node:
                    case (
                        ast.Name(name, ast.Load())
                        | ast.Attribute(_, name, ast.Load())
                        | ast.alias(name)
                    ):
                        names[name] += 1
                    case ast.Constant(str(value)):
                        # Dotted names and module:member lookups can bypass ordinary imports.
                        member = value.rpartition(":")[2].rpartition(".")[2]
                        if member.isidentifier():
                            names[member] += 1
        return names

    @cache
    def local(root: str) -> bool:
        package = root.removesuffix("/__init__.py")
        name = package.removeprefix("src/")
        other = "src/" + name if package == name else name
        return (
            name.isidentifier()
            and "src/__init__.py" not in paths
            and not any(p == other + ".py" or p.startswith(other + "/") for p in paths)
            and all(_parameter_writes(trees[p], references()) for p in scope.unknown[root])
        )

    @cache
    def imports(path: str) -> set[str] | None:
        writers = {p.rpartition("/")[2][:-3] for p in scope.unknown[_package(path)]}
        return _imports(trees[path], roots, writers)

    @cache
    def clean(path: str) -> bool:
        root = _package(path)
        directory = path.rpartition("/")[0]
        pending = {path, root}
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current in scope.unknown[root] or current not in paths or len(seen) >= 64:
                return False
            seen.add(current)
            names = imports(current)
            if names is None or len(names) > 64 or not _module_path(current, paths):
                return False
            pending.update({f"{directory}/{name}.py" for name in names} - seen)
        return True

    def isolated(link: Link) -> bool:
        return (
            local(_package(link.caller.path))
            and clean(link.caller.path)
            and clean(link.target.path)
        )

    return isolated


def candidates(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[tuple[Link, ...], MethodScope | None]:
    """Lend the checked scope to the other source proofs during construction."""
    if not sources or not (rows := _rows(catalog)):
        return (), None
    functions = {}
    targets = {}
    paths = {r.path for r in rows.values()}
    scope = method_scope(sources, trees)
    if scope is None:
        return (), None
    isolated = _isolated_calls(scope, trees, set(sources)) if scope.unknown else None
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
                return (), scope
            tree = trees[caller.path]
            if scope.replaced(link, module, isolated=isolated):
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
    return tuple(result), scope
