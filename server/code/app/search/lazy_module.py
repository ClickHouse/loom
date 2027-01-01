"""Verify a package hook that imports a named submodule on first access."""

from __future__ import annotations

import ast

from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import import_candidates, join_spec


def _argument(fn: ast.FunctionDef) -> str:
    args = fn.args
    names = [*args.posonlyargs, *args.args]
    if (
        fn.decorator_list
        or fn.type_params
        or len(names) != 1
        or args.defaults
        or args.vararg
        or args.kwarg
        or args.kwonlyargs
    ):
        return ""
    return names[0].arg


def _body(fn: ast.FunctionDef) -> list[ast.stmt]:
    return fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body


def _unique(tree: ast.Module, name: str) -> bool:
    scope = py_member_reads._binding_nodes(tree)
    bindings = binding_counts(scope)
    return (
        bindings[name] == 1
        and not bindings["*"]
        and not bindings["__name__"]
        and not any(map(namespace_access, scope))
        and not any(isinstance(n, ast.Global) for n in ast.walk(tree))
        and not writes_attribute(ast.walk(tree), {name, "__name__", "import_module"})
    )


def _factory(
    path: str, tree: ast.Module, before: list[ast.stmt], name: str, trees: dict[str, ast.Module]
) -> tuple[ast.Module, ast.FunctionDef, str] | None:
    """Follow one explicit import to a factory that closes over the package name."""
    if not _unique(tree, name):
        return None
    if origin := py_member_reads._from_imports(list(before)).get(name):
        spec, name = origin
        # An absolute import starts at a source root, never in the package.
        base = path if spec.startswith(".") else ""
        paths = trees.keys() & set(import_candidates(base, spec))
        if len(paths) != 1 or trees.keys() & set(import_candidates(base, join_spec(spec, name))):
            return None
        source = paths.pop()
        tree = trees[source]
        if not source.endswith(".py") or not _unique(tree, name):
            return None
        before = tree.body
    for fn in before:
        if not isinstance(fn, ast.FunctionDef) or fn.name != name or not (package := _argument(fn)):
            continue
        match _body(fn):
            case [ast.FunctionDef() as hook, ast.Return(value=ast.Name(id=returned))]:
                if hook.name == returned and binding_counts(ast.walk(fn))[package] == 1:
                    return tree, hook, package
    return None


def _hook(
    path: str, tree: ast.Module, trees: dict[str, ast.Module]
) -> tuple[ast.Module, ast.FunctionDef, str] | None:
    for i, stmt in enumerate(tree.body):
        match stmt:
            case ast.FunctionDef(name="__getattr__"):
                return tree, stmt, "__name__"
            case ast.Assign(
                targets=[ast.Name(id="__getattr__")],
                value=ast.Call(func=ast.Name(id=name), args=[ast.Name(id="__name__")], keywords=[]),
            ):
                return _factory(path, tree, tree.body[:i], name, trees)
    return None


def _listed(tree: ast.Module, names: ast.expr, module: str) -> bool:
    if isinstance(names, ast.Name):
        # A second read can mutate the collection or give a caller an alias.
        key = names.id
        uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == key]
        if len(uses) != 2 or binding_counts(ast.walk(tree))[key] != 1:
            return False
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and stmt.targets[0] in uses:
                names = stmt.value
                break
    return (
        isinstance(names, ast.List | ast.Tuple | ast.Set)
        and all(isinstance(n, ast.Constant) and isinstance(n.value, str) for n in names.elts)
        and any(isinstance(n, ast.Constant) and n.value == module for n in names.elts)
    )


def _imports(stmt: ast.stmt, name: str) -> bool:
    match stmt:
        case ast.Import(names=[ast.alias(name=module, asname=None)]):
            return module == name
    return False


def _matches(stmt: ast.stmt, source: str) -> bool:
    """Compare syntax without relying on formatting or quote style."""
    return ast.dump(stmt) == ast.dump(ast.parse(source).body[0])


def _returns(
    tree: ast.Module, body: list[ast.stmt], key: str, package: str, *, local: bool
) -> bool:
    call = f"importlib.import_module(f'.{{{key}}}', {package})"
    match body:
        case [ast.Return() as result]:
            return _matches(result, f"return {call}")
        case [ast.Assign(targets=[ast.Name(id=name)]) as load, *cache, ast.Return() as result]:
            if not _matches(load, f"{name} = {call}") or not _matches(result, f"return {name}"):
                return False
            if not cache:
                return True
            if len(cache) != 1:
                return False
            counts = binding_counts(ast.walk(tree))
            if local and not counts["globals"] and _matches(cache[0], f"globals()[{key}] = {name}"):
                return True
            return (
                counts["sys"] == 1
                and any(_imports(n, "sys") for n in tree.body)
                and _matches(cache[0], f"sys.modules[{package}].__dict__[{key}] = {name}")
            )
    return False


def loads_submodule(path: str, tree: ast.Module, module: str, trees: dict[str, ast.Module]) -> bool:
    """Only the first branch can prove what the hook returns for a listed name."""
    spec = path.removeprefix("src/").removesuffix("/__init__.py").replace("/", ".")
    if (
        not path.endswith("/__init__.py")
        or trees.keys() & set(import_candidates("", spec)) != {path}
        or trees.keys() & set(import_candidates("", "importlib"))
        or binding_counts(py_member_reads._binding_nodes(tree))[module]
        or not _unique(tree, "__getattr__")
        or not (found := _hook(path, tree, trees))
    ):
        return False
    owner, hook, package = found
    body = _body(hook)
    counts = binding_counts(ast.walk(owner))
    if (
        not (key := _argument(hook))
        or counts[key] != 1
        or counts["importlib"] != 1
        or counts["__name__"]
        or any(isinstance(n, ast.Yield | ast.YieldFrom) for n in ast.walk(hook))
    ):
        return False
    if body and _imports(body[0], "importlib"):
        body = body[1:]
        imported = True
    else:
        imported = any(_imports(n, "importlib") for n in owner.body)
    if not body or not isinstance(guard := body[0], ast.If):
        return False
    match guard.test:
        case ast.Compare(left=ast.Name(id=arg), ops=[ast.In()], comparators=[names]):
            if arg != key or not _listed(owner, names, module):
                return False
        case _:
            return False
    branch = guard.body
    if _imports(branch[0], "importlib"):
        branch = branch[1:]
        imported = True
    return imported and _returns(owner, branch, key, package, local=owner is tree)
