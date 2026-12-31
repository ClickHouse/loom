"""Check the public import and the declaration of a function or method on the page."""

from __future__ import annotations

import ast
import asyncio
import re
import time
from contextlib import aclosing
from dataclasses import dataclass
from symtable import SymbolTable, symtable

from starlette.exceptions import HTTPException

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app.index import gitrepo
from server.code.app.index.denylist import under_prefixes
from server.code.app.index.mirrors import present_dir
from server.code.app.read import _verified_blob
from server.code.app.search_legs import resolve_deadline_ms
from server.code.app.stable_head import at_stable_head
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import (
    first_present_candidate,
    join_spec,
    module_scope,
)
from server.code.domain.index.repos import externally_indexed, repo_for_namespace
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.core import ch, request_work
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations
from server.observability.budgets import effective_budget_ms
from server.settings.catalog import OP_BUDGETS_P99_MS

_MODULE = re.compile(r"(src/)?([A-Za-z_]\w*)/(?:([A-Za-z_]\w*)/)?[A-Za-z_]\w*\.py", re.ASCII)
_MAX_SECONDS = 0.15  # not a setting: limit the share an optional check takes of the search budget


def _changes_method(tree: ast.Module, owner: str, method: str) -> bool:
    # A qualified write can replace the class on a module or the method on an
    # alias of the class. Decline either name without guessing the receiver.
    names = {owner, method}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and node.attr in names
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, (ast.Name, ast.Attribute))
            and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr)
            in ("setattr", "delattr")
            and len(node.args) >= 2
            and (not isinstance(node.args[1], ast.Constant) or node.args[1].value in names)
        ):
            return True
    return False


def _explicit_module(path: str, source: str, name: str, method: str) -> str | None:
    spec, member = py_member_reads.call_bindings(path, source).imports.get(name, ("", ""))
    if member != name or spec.startswith(".."):
        return None
    tree = ast.parse(source)
    if method and _changes_method(tree, name, method):
        return None
    # The binding table includes conditional imports. Require a direct one.
    direct = [
        item
        for item in tree.body
        if isinstance(item, ast.ImportFrom)
        for alias in item.names
        if (alias.asname or alias.name) == name
    ]
    return spec if len(direct) == 1 else None


def _class_body(tree: ast.Module, module: SymbolTable, owner: str, method: str) -> list[ast.stmt]:
    """The class must declare the method itself and keep that binding."""
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
    scopes = module.lookup(owner).get_namespaces()
    if (
        len(classes) != 1
        or classes[0].decorator_list
        or classes[0].keywords
        or len(scopes) != 1
        or scopes[0].get_type() != "class"
    ):
        return []
    cls, scope = classes[0], scopes[0]
    statements = py_member_reads._binding_nodes(ast.Module(body=cls.body, type_ignores=[]))
    definitions = py_member_reads._definitions(
        statements, scope, py_member_reads._child_scopes(scope)
    )
    if (
        any(isinstance(n, ast.Return) for n in statements)
        or method not in definitions
        or scope.lookup(method).is_declared_global()
        or _changes_method(tree, owner, method)
    ):
        return []
    return cls.body


def _definition(row: CodeUnit, text: str, name: str, method: str = "") -> bool:
    # The defining module can be much larger than the package initializer. Check
    # the extent and bindings on one tree without resolving its outgoing calls.
    try:
        tree = ast.parse(text)
        module = symtable(text, row.path, "exec")
        statements = py_member_reads._binding_nodes(tree)
    except (SyntaxError, RecursionError):
        return False
    # Both parsers accept a return outside a function. A wildcard can hide
    # the declaration even when the symbol table lists no competing import.
    if any(isinstance(n, ast.Return) for n in statements) or "*" in py_member_reads._from_imports(
        statements
    ):
        return False
    children = py_member_reads._child_scopes(module)
    if name not in py_member_reads._definitions(statements, module, children):
        return False
    body = _class_body(tree, module, name, method) if method else tree.body
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.decorator_list
        and node.name == (method or name)
        and (node.lineno, node.end_lineno) == (row.start_line, row.end_line)
        for node in body
    )


def imported_function(
    entry: str, name: str, texts: dict[str, str], modules: set[str], method: str = ""
) -> str | None:
    """Follow at most two package initializers to a module on this page."""
    present = set(texts) | modules
    visited = set()
    for _ in range(2):
        if entry not in texts or not (spec := _explicit_module(entry, texts[entry], name, method)):
            return None
        if first_present_candidate(entry, join_spec(spec, name), present):
            return None
        visited.add(entry)
        entry = first_present_candidate(entry, spec, present)
        if entry in modules:
            # A dotted import can skip an initializer that still runs and
            # changes the class. Only use a method after checking every one.
            if method and visited != texts.keys():
                return None
            return entry
    return None


@dataclass(frozen=True)
class _Plan:
    entry: str
    name: str
    method: str
    packages: set[str]
    shadows: set[str]
    modules: dict[str, CodeUnit]


def _plan(spelling: tuple[str, str], rows: list[CodeUnit]) -> _Plan | None:
    package, target = spelling
    name, _, method = target.partition(".")
    suffix = "::" + target.replace(".", "::")
    modules: dict[str, CodeUnit] = {}
    layouts = set()
    for row in rows:
        if not row.symbol.endswith(suffix):
            continue
        match = _MODULE.fullmatch(row.path)
        if (
            not match
            or row.path.endswith("/__init__.py")
            or row.kind != "function"
            or not row.body
            or (method and not row.body.lstrip().startswith(("def ", "async def ")))
            or row.elided
            or row.path in modules
            or row.namespace
            or row.symbol != module_scope(row.path) + suffix
        ):
            return None
        modules[row.path] = row
        layouts.add((match[1] or "", match[2], match[3]))
    if len(layouts) != 1 or len(modules) > 3:
        return None
    root, owner, nested = layouts.pop()
    directories = {package, owner}
    if nested:
        # A second initializer can either be another package or a subpackage.
        if not method or package != owner:
            return None
        directories.add(f"{owner}/{nested}")
    packages = {f"{root}{p}/__init__.py" for p in directories}
    # A second source root, module or package of the same name makes this ambiguous.
    shadows = {
        f"{base}{p}{ext}"
        for p in directories
        for base in ("", "src/")
        for ext in (".py", "/__init__.py")
    } - packages
    shadows |= {p[:-3] + "/__init__.py" for p in modules}
    # Importing a submodule can replace a package attribute without an assignment.
    shadows |= {f"{root}{p}/{name}{ext}" for p in directories for ext in (".py", "/__init__.py")}
    return _Plan(f"{root}{package}/__init__.py", name, method, packages, shadows, modules)


async def _verify(repo: CodeRepo, org: str, ns: str, head: str, plan: _Plan) -> str | None:
    cfg = repo_for_namespace(org, ns)
    if (
        not cfg
        or not under_prefixes(cfg.path_prefixes, "")
        or externally_indexed(cfg)
        or not (directory := await present_dir(cfg))
    ):
        return None
    paths = plan.packages | plan.modules.keys()
    files = await repo.file_rows_for_paths(org, ns, sorted(paths | plan.shadows))
    if files.keys() != paths or any(
        not row.get("indexed_commit") or row.get("index_error") != "" or not row.get("blob_sha")
        for row in files.values()
    ):
        return None
    async with aclosing(gitrepo.LocalBlobBatch(directory)) as batch:
        texts = {}
        for path in sorted(plan.packages):
            data, _ = await _verified_blob(
                directory, path, head, files[path]["blob_sha"], max_bytes=16384, batch=batch
            )
            if not data:
                return None
            texts[path] = data.decode()
        target = await asyncio.to_thread(
            imported_function, plan.entry, plan.name, texts, set(plan.modules), plan.method
        )
        if not target or (paths & plan.shadows) - {target}:
            return None
        body, _ = await _verified_blob(
            directory, target, head, files[target]["blob_sha"], max_bytes=131072, batch=batch
        )
    row = plan.modules[target]
    if not body or not 1 <= row.start_line <= row.end_line <= files[target]["loc"]:
        return None
    text = body.decode()
    actual = "\n".join(text.split("\n")[row.start_line - 1 : row.end_line])
    if actual != row.body.removesuffix("\n") or not await asyncio.to_thread(
        _definition, row, text, plan.name, plan.method
    ):
        return None
    return row.symbol


async def check_public_import(
    org: str, ns: str, request: CodeSearchInput, out: CodeSearchOutput, started: float
) -> tuple[str, str] | None:
    """Decline an uncertain owner without changing the ranked page."""
    spelling = request._public_spelling
    commit = out.as_of.get("commit", "")
    if (
        not spelling
        or not re.fullmatch("[0-9a-f]{40}", commit or "")
        or out.as_of.get("lag_commits")
        or out.as_of.get("stale_reason") not in (None, "", "mirror_not_fetched")
        or out.partial
        or out.abstain
        or out.epistemic
        or out.history
        or len(out.results) < 2
        or request.report
        or request.path_prefix
        or request.track_path
        or request.focus_paths
        or request.min_fan_in
        or request.exclude_unit_ids
        or request.pattern
        or request.langs
        or request.path_globs
        or request.exclude_globs
        or request.cursor
        or request.splits_audience()
    ):
        return None
    if not (plan := _plan(spelling, out.results)):
        return None
    wall = effective_budget_ms("code.search", OP_BUDGETS_P99_MS["code.search"]) / 1000
    seconds = min(_MAX_SECONDS, (wall - request_work.age_s()) / 2)
    if deadline := resolve_deadline_ms(request.deadline_ms):
        seconds = min(seconds, started + (deadline - 50) / 1000 - time.monotonic())
    if seconds <= 0:
        return None
    repo = CodeRepo()

    async def build(head: str) -> str | None:
        if head != commit:
            return None
        return await _verify(repo, org, ns, head, plan)

    try:
        with (
            ch.stops_when_cut(),
            ch.statement_timeout(seconds),
            ch.statement_ceilings(
                max_rows_to_read=250_000,
                max_bytes_to_read=32_000_000,
                max_result_rows=128,
                max_result_bytes=256_000,
            ),
        ):
            async with asyncio.timeout(seconds):
                symbol, head, kept = await at_stable_head(
                    repo, org, ns, build, what="checking a public import"
                )
        if symbol and head == commit and kept:
            return symbol, ".".join(spelling)
    except Exception as exc:
        # An optional import must not fail a search. Refusals still reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        degradations.partial("code_index", "public_import_unavailable", exc)
    return None
