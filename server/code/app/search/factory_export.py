"""Verify an exported factory, its constructor and the decorator at one indexed head."""

from __future__ import annotations

import ast

from server.code.app.search import public_import
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.state import _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import first_present_candidate
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo

_DISPATCH = {"__init__", "__new__", "__getattribute__", "__setattr__", "__bases__", "__class__"}


def _returns_class(fn: ast.FunctionDef, member: str) -> bool:
    args = fn.args.posonlyargs + fn.args.args
    last = fn.body[-1]
    return (
        not fn.decorator_list
        and bool(args)
        and len(args) - len(fn.args.defaults) <= 1
        and None not in fn.args.kw_defaults
        and isinstance(last, ast.Return)
        and isinstance(last.value, ast.Name)
        and last.value.id == args[0].arg
        and binding_counts(ast.walk(fn))[args[0].arg] == 1
        and not any(
            namespace_access(n)
            or isinstance(n, (ast.Yield, ast.YieldFrom))
            or (isinstance(n, ast.Return) and n is not last)
            for n in ast.walk(fn)
        )
        and not writes_attribute(ast.walk(fn), _DISPATCH | {member})
    )


def _wraps_class(
    tree: ast.Module, cls: ast.ClassDef, definitions: frozenset[str], member: str
) -> bool:
    """A class may be passed through local functions that add unrelated methods."""
    functions = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name in definitions:
            functions[stmt.name] = stmt
        if not (
            isinstance(stmt, ast.Assign)
            and stmt.lineno > cls.lineno
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == cls.name
            and isinstance(stmt.value, ast.Call)
        ):
            continue
        value: ast.expr = stmt.value
        while isinstance(value, ast.Call):
            if (
                not isinstance(value.func, ast.Name)
                or len(value.args) != 1
                or value.keywords
                or not (fn := functions.pop(value.func.id, None))
                or not _returns_class(fn, member)
            ):
                return False
            value = value.args[0]
        return isinstance(value, ast.Name) and value.id == cls.name
    return False


def _declares(body: list[ast.stmt], unit: CodeUnit) -> bool:
    return any(
        isinstance(n, ast.FunctionDef)
        and not n.decorator_list
        and n.name == bare_name(unit.symbol)
        and n.lineno == unit.start_line
        and n.end_lineno == unit.end_line
        for n in body
    )


def _targets_class(node: ast.AST, owner: str) -> bool:
    match node:
        case ast.Attribute(value=ast.Name(id=name)) | ast.Call(args=[ast.Name(id=name), *_]):
            return name == owner
    return False


def _declares_receiver(text: str, factory: CodeUnit, method: CodeUnit, names: set[str]) -> bool:
    if not public_import._matches_lines([factory, method], text, text.count("\n") + 1):
        return False
    if not (parsed := public_import._module(text, factory.path)):
        return False
    tree, module, statements = parsed
    children = py_member_reads._child_scopes(module)
    definitions = py_member_reads._definitions(statements, module, children)
    _, owner, member = method.symbol.split("::")
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
    if (
        bare_name(factory.symbol) not in definitions
        or not _declares(tree.body, factory)
        or len(classes) != 1
        or public_import._changes_export(tree, names, bindings=statements, related=True)
        # Another class can install its own hooks. Check import-time writes
        # and explicit references to this receiver inside functions.
        or writes_attribute(public_import._import_scope(statements), _DISPATCH)
        or writes_attribute((n for n in ast.walk(tree) if _targets_class(n, owner)), _DISPATCH)
    ):
        return False
    cls = classes[0]
    if owner not in definitions and (
        binding_counts(statements)[owner] != 2
        or owner in py_member_reads._global_rebindings(children)
        or not _wraps_class(tree, cls, definitions, member)
    ):
        return False
    scope = py_member_reads._binding_nodes(ast.Module(body=cls.body, type_ignores=[]))
    counts = binding_counts(n for n in scope if not isinstance(n, ast.arg))
    constructors = [
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "__init__" and not n.decorator_list
    ]
    return (
        not (cls.decorator_list or cls.bases or cls.keywords)
        and not any(isinstance(n, (ast.Global, ast.Return)) for n in scope)
        and counts[member] == 1
        and _declares(cls.body, method)
        and not any(counts[name] for name in _DISPATCH - {"__init__"})
        and counts["__init__"] == len(constructors) <= 1
        and not any(public_import._changes_receiver(n) for n in ast.walk(cls))
    )


async def binds_factory(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    owner: str,
    unit: CodeUnit,
    helper: CodeUnit | None,
    method: CodeUnit,
) -> bool:
    """Follow the public export and any forwarding import in one bounded lookup."""
    factory = helper or unit
    related = public_import._Related(unit.symbol, "", (helper,)) if helper else None
    plan = public_import._plan((owner, bare_name(unit.symbol)), [unit], related=related)
    if (
        not plan
        or method.path != factory.path
        or method.symbol.count("::") != 2
        or method.namespace
        or factory.namespace
        or not public_import._MODULE.fullmatch(factory.path)
        or factory.path.endswith("/__init__.py")
    ):
        return False
    modules = {unit.path, factory.path}
    if (plan.shadows & modules) - {unit.path}:
        return False
    names = {plan.name, bare_name(factory.symbol), *method.symbol.split("::")[1:]}

    def match(texts: dict[str, str]) -> str | None:
        packages = {path: texts[path] for path in plan.packages}
        target = public_import.imported_function(
            plan.entry, plan.name, packages, {unit.path}, related=frozenset(names | _DISPATCH)
        )
        if target != unit.path:
            return None
        source = texts[unit.path]
        if helper and not public_import._matches_source(
            [unit], source, source.count("\n") + 1, "", None
        ):
            return None
        if factory.path != unit.path:
            spec = public_import._explicit_module(
                unit.path, source, bare_name(factory.symbol), names | _DISPATCH
            )
            if not spec or first_present_candidate(unit.path, spec, set(texts)) != factory.path:
                return None
        if not _declares_receiver(texts[factory.path], factory, method, names):
            return None
        return unit.symbol

    sources = public_import.RankedSources(plan.packages, modules, plan.shadows, match)
    return await public_import._ranked_export(repo, org, ns, st, sources) == unit.symbol
