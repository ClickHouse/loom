"""Recognize class decorators that build records from the declared class."""

from __future__ import annotations

import ast

from server.code.app.search.python_bindings import binding_counts
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import import_candidates


def _unique(tree: ast.Module, name: str) -> bool:
    scope = py_member_reads._binding_nodes(tree)
    return binding_counts(n for n in scope if not isinstance(n, ast.arg))[name] == 1 and not any(
        isinstance(n, ast.Global) and name in n.names for n in ast.walk(tree)
    )


def _from_builder(tree: ast.Module, name: str) -> bool:
    """Require a local builder that stores the given class and returns an instance result."""
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    if len(classes) != 1 or not _unique(tree, name):
        return False
    cls = classes[0]
    if cls.decorator_list or cls.bases or cls.keywords:
        return False
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    init, build = methods.get("__init__"), methods.get("build_class")
    scope = py_member_reads._binding_nodes(ast.Module(body=cls.body, type_ignores=[]))
    counts = binding_counts(scope)
    if (
        not init
        or not build
        or counts["__init__"] != 1
        or counts["build_class"] != 1
        or counts["__new__"]
        or init.decorator_list
        or build.decorator_list
        or len(init.args.args) < 2
        or len(build.args.args) != 1
        or init.args.posonlyargs
        or build.args.posonlyargs
    ):
        return False
    instance, parameter = (arg.arg for arg in init.args.args[:2])
    stored = {
        stmt.targets[0].attr
        for stmt in init.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Attribute)
        and isinstance(stmt.targets[0].value, ast.Name)
        and stmt.targets[0].value.id == instance
        and isinstance(stmt.value, ast.Name)
        and stmt.value.id == parameter
    }
    receiver = build.args.args[0].arg
    returns = [node for node in ast.walk(build) if isinstance(node, ast.Return)]
    if not stored or returns != build.body[-1:]:
        return False
    result = returns[0].value
    if isinstance(result, ast.Attribute) and isinstance(result.value, ast.Name):
        return result.value.id == receiver and result.attr in stored
    if not isinstance(result, ast.Name):
        return False
    # Every branch producing the local result must use the builder.
    values = [
        node.value
        for node in ast.walk(build)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == result.id
    ]
    return (
        bool(values)
        and binding_counts(ast.walk(build))[result.id] == len(values)
        and all(
            isinstance(value, ast.Call)
            and any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id == receiver
                and n.func.attr in methods
                for n in ast.walk(value)
            )
            for value in values
        )
    )


def _builds_class(fn: ast.FunctionDef, tree: ast.Module) -> bool:
    """Check the declared class argument and the method that builds the result."""
    if fn.decorator_list or len(fn.args.args) != 1 or fn.args.posonlyargs:
        return False
    cls = fn.args.args[0].arg
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    if returns != fn.body[-1:]:
        return False
    match returns[0].value:
        case ast.Call(
            func=ast.Attribute(value=ast.Name(id=builder), attr="build_class"), args=[], keywords=[]
        ):
            pass
        case _:
            return False
    bindings = binding_counts(ast.walk(fn))
    if bindings[cls] != 1 or bindings[builder] != 1:
        return False
    return any(
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == builder
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and bool(stmt.value.args)
        and isinstance(stmt.value.args[0], ast.Name)
        and stmt.value.args[0].id == cls
        and _from_builder(tree, stmt.value.func.id)
        for stmt in fn.body
    )


def _builder_factory(fn: ast.FunctionDef, options: set[str], tree: ast.Module) -> bool:
    params = {p.arg for p in fn.args.args + fn.args.kwonlyargs}
    if fn.decorator_list or not {"slots", "repr", "init", *options} <= params:
        return False
    wrappers = [n for n in fn.body if isinstance(n, ast.FunctionDef)]
    if len(wrappers) != 1 or not _builds_class(wrappers[0], tree):
        return False
    name = wrappers[0].name
    scope = py_member_reads._binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    if binding_counts(scope)[name] != 1:
        return False
    returned = [n for n in scope if isinstance(n, ast.Return)]
    if len(returned) == 1:
        value = returned[0].value
        return returned[0] is fn.body[-1] and isinstance(value, ast.Name) and value.id == name
    # A decorator that works with or without options returns the wrapper
    # when its optional class argument is omitted.
    match fn.body[-2:]:
        case [
            ast.If(
                test=ast.Compare(
                    left=ast.Name(id=arg), ops=[ast.Is()], comparators=[ast.Constant(value=None)]
                ),
                body=[ast.Return(value=ast.Name(id=wrap))],
                orelse=[],
            ),
            ast.Return(
                value=ast.Call(func=ast.Name(id=call), args=[ast.Name(id=source)], keywords=[])
            ),
        ]:
            return (
                len(returned) == 2
                and wrap == name == call
                and source == arg
                and bool(fn.args.args)
                and arg == fn.args.args[0].arg
                and not fn.args.posonlyargs
                and len(fn.args.defaults) == len(fn.args.args)
                and isinstance(fn.args.defaults[0], ast.Constant)
                and fn.args.defaults[0].value is None
                and arg not in options
                and not binding_counts(scope)[arg]
            )
    return False


def builds_record(cls: ast.ClassDef, path: str, trees: dict[str, ast.Module]) -> bool:
    """A class decorator can replace the declared receiver before the factory runs."""
    if len(cls.decorator_list) != 1:
        return False
    decorator = cls.decorator_list[0]
    options: set[str] = set()
    if isinstance(decorator, ast.Call):
        if decorator.args:
            return False
        for kw in decorator.keywords:
            if (
                not kw.arg
                or not isinstance(kw.value, ast.Constant)
                or not isinstance(kw.value.value, bool)
            ):
                return False
            options.add(kw.arg)
        decorator = decorator.func
    if not isinstance(decorator, ast.Name) or not _unique(trees[path], decorator.id):
        return False
    name, tree = decorator.id, trees[path]
    for stmt in tree.body:
        if not isinstance(stmt, ast.ImportFrom) or not any(
            a.name == name and not a.asname for a in stmt.names
        ):
            continue
        if stmt.lineno >= cls.lineno:
            return False
        if not stmt.level:
            return (
                stmt.module == "dataclasses"
                and name == "dataclass"
                and not trees.keys() & set(import_candidates("", "dataclasses"))
            )
        sibling = f"{path.rpartition('/')[0]}/{stmt.module}.py"
        if stmt.level != 1 or sibling not in trees or not _unique(trees[sibling], name):
            return False
        tree = trees[sibling]
        break
    return bool(options) and any(
        isinstance(n, ast.FunctionDef)
        and n.name == name
        and (tree is not trees[path] or n.lineno < cls.lineno)
        and _builder_factory(n, options, tree)
        for n in tree.body
    )
