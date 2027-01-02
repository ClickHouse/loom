"""Follow a public import to a verified declaration in the search results."""

from __future__ import annotations

import ast
import asyncio
import re
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from symtable import SymbolTable, symtable

from starlette.exceptions import HTTPException

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app.index.denylist import under_prefixes
from server.code.app.index.mirrors import present_dir
from server.code.app.read import PreviewReader, _preview_batch, _verified_blob
from server.code.app.search.priors import _noise_path, asks_for_implementation
from server.code.app.search.python_bindings import (
    binding_counts,
    identity_check,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.app.search_legs import resolve_deadline_ms
from server.code.app.stable_head import at_stable_head
from server.code.domain.deadline import Budget
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import (
    first_present_candidate,
    join_spec,
    module_scope,
)
from server.code.domain.index.repos import RepoConfig, externally_indexed, repo_for_namespace
from server.code.domain.units import CodeUnit, _without_repeated_context
from server.code.store.index import CodeRepo
from server.core import ch, request_work
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations
from server.observability.budgets import effective_budget_ms
from server.settings.catalog import OP_BUDGETS_P99_MS

_MODULE = re.compile(r"(src/)?([A-Za-z_]\w*)/(?:([A-Za-z_]\w*)/)?[A-Za-z_]\w*\.py", re.ASCII)
# A cold local reader can take longer than the excerpt check allows. Spend
# that time only when a verified call could bring a missing body onto the page.
_MAX_SECONDS = 0.15  # not a setting: limit the share an excerpt takes of the search budget
_RANK_SECONDS = 0.35  # not a setting: one optional read within the same request budget


def _import_scope(bindings: list[ast.AST]) -> list[ast.AST]:
    # Class bodies execute on import. Comprehension variables are local,
    # but a target can also write to a module attribute or dictionary.
    scope = bindings.copy()
    targets: list[ast.AST] = []
    for node in scope:
        if isinstance(node, ast.ClassDef):
            scope.extend(
                py_member_reads._binding_nodes(ast.Module(body=node.body, type_ignores=[]))
            )
        elif isinstance(node, ast.comprehension):
            targets.extend(ast.walk(node.target))
    return scope + targets


def _changes_export(
    tree: ast.Module,
    names: set[str],
    *,
    bindings: list[ast.AST] | None = None,
    related: bool = False,
) -> bool:
    scope = _import_scope(
        bindings if bindings is not None else py_member_reads._binding_nodes(tree)
    )
    if any(map(namespace_access, scope)):
        return True
    # An initializer can call a function that replaces a helper or marker.
    # Check explicit writes through any alias, but a dynamic setter in an
    # unrelated function need not change the module.
    return writes_attribute(
        ast.walk(tree) if bindings is None or related else scope, names, dynamic=not related
    )


def _explicit_module(path: str, source: str, name: str, names: set[str]) -> str | None:
    spec, member = py_member_reads.call_bindings(path, source).imports.get(name, ("", ""))
    if member != name or spec.startswith(".."):
        return None
    tree = ast.parse(source)
    if _changes_export(tree, names):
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


def _class_body(
    tree: ast.Module, module: SymbolTable, owner: str, methods: set[str]
) -> list[ast.stmt]:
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
        or not methods <= definitions
        or any(scope.lookup(method).is_declared_global() for method in methods)
        or _changes_export(tree, {owner, *methods})
    ):
        return []
    return cls.body


@dataclass(frozen=True)
class _Related:
    public: str
    marker: str
    helpers: tuple[CodeUnit, ...]

    def names(self) -> frozenset[str]:
        # A package or its public module can replace a helper through an alias.
        return frozenset(
            {
                self.public.partition("::")[2],
                self.marker,
                *(u.symbol.partition("::")[2] for u in self.helpers),
            }
        )

    def accepts_prefix(self, unit: CodeUnit, node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        # A binding after the visible check can make the marker local in the whole function.
        return unit.symbol == self.public or bool(self.marker and identity_check(node, self.marker))

    def marker_bound(
        self,
        row: CodeUnit,
        tree: ast.Module,
        statements: list[ast.AST],
        children: list[SymbolTable],
    ) -> bool:
        """An initializer can retain an old marker if the helper's module replaces it."""
        if not self.marker or row.path != self.helpers[0].path:
            return True
        if binding_counts(statements)[
            self.marker
        ] != 1 or self.marker in py_member_reads._global_rebindings(children):
            return False
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                targets = stmt.targets
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets = [stmt.target]
            else:
                continue
            if any(isinstance(t, ast.Name) and t.id == self.marker for t in targets):
                return True
        return False


def _module(text: str, path: str) -> tuple[ast.Module, SymbolTable, list[ast.AST]] | None:
    # The defining module can be much larger than the package initializer. Check
    # the extent and bindings on one tree without resolving its outgoing calls.
    try:
        tree = ast.parse(text)
        module = symtable(text, path, "exec")
        statements = py_member_reads._binding_nodes(tree)
    except (SyntaxError, RecursionError, ValueError):
        return None
    # Both parsers accept a return outside a function. A wildcard can hide
    # the declaration even when the symbol table lists no competing import.
    if any(isinstance(n, ast.Return) for n in statements) or "*" in py_member_reads._from_imports(
        statements
    ):
        return None
    return tree, module, statements


def _changes_receiver(node: ast.AST) -> bool:
    # A constructor can install a handler through a saved setter or dictionary.
    match node:
        case ast.FunctionDef(name="__getattribute__" | "__setattr__"):
            return True
        case ast.Name(id=name) | ast.alias(name=name):
            return name in {"setattr", "delattr", "vars", "exec"}
        case ast.Attribute(attr=name):
            return name in {
                "__dict__",
                "__class__",
                "__setattr__",
                "__delattr__",
                "setattr",
                "delattr",
            }
    return False


def callback_methods(
    text: str, chain: list[CodeUnit], *, direct: bool, hooks: frozenset[str] = frozenset()
) -> bool:
    """Check the enclosing class, including writes outside the callback's method."""
    parts = chain[0].symbol.split("::")
    if len(parts) != 3 or not (parsed := _module(text, chain[0].path)):
        return False
    tree, module, statements = parsed
    owner = parts[1]
    if owner not in py_member_reads._definitions(
        statements, module, py_member_reads._child_scopes(module)
    ):
        return False
    methods = {unit.symbol.rpartition("::")[2]: unit for unit in chain}
    body = _class_body(tree, module, owner, set(methods))
    if not body or any(_changes_receiver(n) for stmt in body for n in ast.walk(stmt)):
        return False
    # The ranked chunks can omit a local base or an alias to it.
    if hooks and (
        _changes_export(tree, set(hooks)) or hooks.intersection(binding_counts(ast.walk(tree)))
    ):
        return False
    for node in body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not (unit := methods.pop(node.name, None)):
            continue
        if direct and node.decorator_list:
            # An unshadowed static method can compute a value without binding self.
            if (
                unit is not chain[-1]
                or len(node.decorator_list) != 1
                or not isinstance(node.decorator_list[0], ast.Name)
                or node.decorator_list[0].id != "staticmethod"
                or "staticmethod" in module.get_identifiers()
                or module.lookup(owner).get_namespaces()[0].lookup("staticmethod").is_local()
            ):
                return False
        elif any(
            not isinstance(d, ast.Name) or d.id in {"staticmethod", "classmethod", "property"}
            for d in node.decorator_list
        ):
            return False
        start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
        if start != unit.start_line or node.end_lineno != unit.end_line:
            return False
    return not methods


def _definition(
    row: CodeUnit,
    text: str,
    name: str,
    method: str = "",
    *,
    companions: tuple[CodeUnit, ...] = (),
    related: _Related | None = None,
) -> bool:
    if not (parsed := _module(text, row.path)):
        return False
    tree, module, statements = parsed
    children = py_member_reads._child_scopes(module)
    if related and not related.marker_bound(row, tree, statements, children):
        return False
    definitions = py_member_reads._definitions(statements, module, children)
    if name not in definitions:
        return False
    names = {name, *related.names()} if related else {name}
    if not method and _changes_export(
        tree, names, bindings=statements, related=related is not None
    ):
        return False
    body = _class_body(tree, module, name, {method}) if method else tree.body
    for unit in (row, *companions):
        target = name if unit is row else unit.symbol.partition("::")[2]
        if target not in definitions:
            return False
        if not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.decorator_list
            and node.name == (method or target)
            and node.lineno == unit.start_line
            and (
                node.end_lineno == unit.end_line
                or (
                    related is not None
                    and unit.end_line < (node.end_lineno or 0)
                    and related.accepts_prefix(unit, node)
                )
            )
            for node in body
        ):
            return False
    return True


def imported_function(
    entry: str,
    name: str,
    texts: dict[str, str],
    modules: set[str],
    method: str = "",
    *,
    related: frozenset[str] = frozenset(),
) -> str | None:
    """Follow at most two package initializers to a module on this page."""
    present = set(texts) | modules
    visited = set()
    for _ in range(2):
        if entry not in texts or not (
            spec := _explicit_module(entry, texts[entry], name, {name, method, *related})
        ):
            return None
        if first_present_candidate(entry, join_spec(spec, name), present):
            return None
        visited.add(entry)
        entry = first_present_candidate(entry, spec, present)
        if entry in modules:
            # A dotted import can skip an initializer that still runs and
            # replaces a binding in the defining module.
            initializer = entry.rpartition("/")[0] + "/__init__.py"
            if initializer not in visited or (method and visited != texts.keys()):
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

    # A related helper can have a marker imported through the same package.
    # The public function itself can span several search results.
    related: _Related | None = None


def _module_paths(name: str) -> set[str]:
    return {f"{base}{name}{ext}" for base in ("", "src/") for ext in (".py", "/__init__.py")}


def _plan(
    spelling: tuple[str, str],
    rows: list[CodeUnit],
    *,
    related: _Related | None = None,
) -> _Plan | None:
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
    shadows = {path for p in directories for path in _module_paths(p)} - packages
    shadows |= {p[:-3] + "/__init__.py" for p in modules}
    # Importing a submodule can replace a package attribute without an assignment.
    shadows |= {f"{root}{p}/{name}{ext}" for p in directories for ext in (".py", "/__init__.py")}
    if related:
        marker, helpers = related.marker, related.helpers
        if len(helpers) not in (1, 2) or len({u.path for u in helpers}) != 1:
            return None
        source = helpers[0].path
        if source.rpartition("/")[0] != f"{root}{owner}":
            return None
        shadows.add(source[:-3] + "/__init__.py")
        if marker:
            shadows.update(
                f"{root}{p}/{marker}{ext}" for p in directories for ext in (".py", "/__init__.py")
            )
    return _Plan(f"{root}{package}/__init__.py", name, method, packages, shadows, modules, related)


def _matches_lines(units: list[CodeUnit], text: str, loc: int) -> bool:
    lines = text.split("\n")
    for unit in units:
        if not 1 <= unit.start_line <= unit.end_line <= loc:
            return False
        actual = "\n".join(lines[unit.start_line - 1 : unit.end_line])
        if actual != unit.body.removesuffix("\n"):
            return False
    return True


def _matches_source(
    units: list[CodeUnit], text: str, loc: int, method: str, related: _Related | None
) -> bool:
    return _matches_lines(units, text, loc) and _definition(
        units[0],
        text,
        units[0].symbol.split("::")[1],
        method,
        companions=tuple(units[1:]),
        related=related,
    )


@dataclass(frozen=True)
class RankedSources:
    """A small set of related definitions that must agree at one indexed head."""

    packages: set[str]
    modules: set[str]
    shadows: set[str]
    match: Callable[[dict[str, str]], str | None]


def module_repository(org: str, ns: str) -> RepoConfig | None:
    """Only a locally indexed, whole repository can establish a package export."""
    cfg = repo_for_namespace(org, ns)
    if not cfg or not under_prefixes(cfg.path_prefixes, "") or externally_indexed(cfg):
        return None
    return cfg


async def _verify(
    repo: CodeRepo,
    org: str,
    ns: str,
    head: str,
    plan: _Plan | RankedSources,
    reader: PreviewReader | None,
) -> str | None:
    if not (cfg := module_repository(org, ns)) or not (directory := await present_dir(cfg)):
        return None
    paths = plan.packages | set(plan.modules)
    if isinstance(plan, _Plan) and plan.related:
        paths.add(plan.related.helpers[0].path)
    files = await repo.file_rows_for_paths(org, ns, sorted(paths | plan.shadows))
    if files.keys() != paths or any(
        not row.get("indexed_commit") or row.get("index_error") != "" or not row.get("blob_sha")
        for row in files.values()
    ):
        return None
    async with aclosing(await _preview_batch(directory, reader)) as batch:
        texts = {}
        for path in sorted(paths if isinstance(plan, RankedSources) else plan.packages):
            data, _ = await _verified_blob(
                directory,
                path,
                head,
                files[path]["blob_sha"],
                max_bytes=16384 if path in plan.packages else 131072,
                batch=batch,
            )
            if data is None:
                return None
            texts[path] = data.decode()
        if isinstance(plan, RankedSources):
            return await asyncio.to_thread(plan.match, texts)
        related = plan.related.names() if plan.related else frozenset()
        target = await asyncio.to_thread(
            imported_function,
            plan.entry,
            plan.name,
            texts,
            set(plan.modules),
            plan.method,
            related=related,
        )
        if not target or (paths & plan.shadows) - {target}:
            return None
        # A new head can retain the public import but replace a helper.
        # Verify every selected span against that head, once per module.
        modules = {target: [plan.modules[target]]}
        if plan.related:
            marker, helpers = plan.related.marker, plan.related.helpers
            source = helpers[0].path
            if (
                marker
                and await asyncio.to_thread(
                    imported_function, plan.entry, marker, texts, {source}, related=related
                )
                != source
            ):
                return None
            modules.setdefault(source, []).extend(helpers)
        for path, units in modules.items():
            body, _ = await _verified_blob(
                directory, path, head, files[path]["blob_sha"], max_bytes=131072, batch=batch
            )
            if not body or not await asyncio.to_thread(
                _matches_source,
                units,
                body.decode(),
                files[path]["loc"],
                plan.method,
                plan.related,
            ):
                return None
    return plan.modules[target].symbol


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
    seconds = _remaining_seconds(_MAX_SECONDS)
    if deadline := resolve_deadline_ms(request.deadline_ms):
        seconds = min(seconds, started + (deadline - 50) / 1000 - time.monotonic())
    symbol = await _verified_symbol(CodeRepo(), org, ns, plan, seconds, commit=commit)
    return (symbol, ".".join(spelling)) if symbol else None


def _remaining_seconds(limit: float) -> float:
    wall = effective_budget_ms("code.search", OP_BUDGETS_P99_MS["code.search"]) / 1000
    return min(limit, (wall - request_work.age_s()) / 2)


async def _verified_symbol(
    repo: CodeRepo,
    org: str,
    ns: str,
    plan: _Plan | RankedSources,
    seconds: float,
    *,
    commit: str = "",
    deadline: Budget | None = None,
    reader: PreviewReader | None = None,
) -> str | None:
    if seconds <= 0:
        return None

    async def build(head: str) -> str | None:
        if (commit and head != commit) or not re.fullmatch("[0-9a-f]{40}", head):
            return None
        return await _verify(repo, org, ns, head, plan, reader)

    started = time.monotonic()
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
        if time.monotonic() - started >= seconds:
            raise TimeoutError
        if symbol and kept and (not commit or head == commit):
            return symbol
    except Exception as exc:
        # An optional import must not fail a search. Refusals still reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        if isinstance(exc, TimeoutError) and deadline is not None:
            deadline.drop("public import cut at the deadline")
        else:
            degradations.partial("code_index", "public_import_unavailable", exc)
    return None


_CALL = re.compile(r"(?<![\w.:>])([a-z][a-z0-9_]*)\.([a-zA-Z][a-zA-Z0-9_]*)\s*\(")


async def _ranked_export(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, plan: _Plan | RankedSources
) -> str | None:
    seconds = _remaining_seconds(_RANK_SECONDS)
    deadline = None
    if budget := st.result.budget:
        left = budget.left_ms()
        share = min(left / 2, left - 50) / 1000
        if share < seconds:
            seconds, deadline = share, budget
    if seconds <= 0:
        if deadline is not None:
            deadline.drop("public import skipped")
        # An unverified order must not answer a later call with more time.
        degradations.unkeepable()
        return None
    # A timed-out check can cancel the pending reader. No later check
    # should wait on that task or share a partially read reply.
    reader, st.result.preview_reader = st.result.preview_reader, None
    return await _verified_symbol(repo, org, ns, plan, seconds, deadline=deadline, reader=reader)


async def binds_helper(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    owner: str,
    unit: CodeUnit,
    marker: str,
    helpers: list[CodeUnit],
) -> bool:
    """Check the public binding through the package initializers at the indexed head."""
    plan = _plan(
        (owner, unit.symbol.partition("::")[2]),
        [_without_repeated_context(unit)],
        related=_Related(unit.symbol, marker, tuple(_without_repeated_context(u) for u in helpers)),
    )
    return bool(plan and await _ranked_export(repo, org, ns, st, plan) == unit.symbol)


async def place_imported(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, ranked: list[CodeUnit], query: str
) -> list[CodeUnit]:
    """Use a file's spare place for the function a package exports from that file."""
    if (
        len(ranked) <= _FIRST_PAGE
        or "." not in query
        or not st.fusion_signals
        or st.constrained
        or st.shape == "symbol"
        or st.reranked
        or st.history_units
        or st.history_section
        or st.result.abstain
        or st.result.partial
        or not asks_for_implementation(query)
    ):
        return ranked
    calls = set(_CALL.findall(query))
    if len(calls) != 1:
        return ranked
    package, name = calls.pop()
    mentioned = set(re.findall(r"\w+", query.casefold()))
    # Only a plain module function can give up its place. A method might
    # be the constructor selected for a named class in the preceding step.
    slots = {
        unit.path: i
        for i, unit in enumerate(ranked[1:_FIRST_PAGE], 1)
        if unit.kind == "function"
        and unit.path.endswith(".py")
        and unit.via != "definition"
        and unit.symbol.partition("::")[0] == module_scope(unit.path)
        and (leaf := unit.symbol.partition("::")[2]).isidentifier()
        and leaf.casefold() not in mentioned
        and not _noise_path(unit.path, prose=True)
    }
    if not slots:
        return ranked
    candidates = [
        (j, unit)
        for j, unit in enumerate(ranked[:_POOL_KEEP])
        if unit.path.endswith(".py")
        and unit.symbol.endswith("::" + name)
        and unit.symbol.count("::") == 1
    ]
    if not any(j >= _FIRST_PAGE and u.path in slots for j, u in candidates):
        return ranked
    plan = _plan((package, name), [_without_repeated_context(u) for _, u in candidates])
    if not plan:
        return ranked
    symbol = await _ranked_export(repo, org, ns, st, plan)
    for j, unit in candidates:
        if j >= _FIRST_PAGE and unit.symbol == symbol and unit.path in slots:
            i = slots[unit.path]
            out = ranked.copy()
            out[i] = unit.model_copy(update={"score": ranked[i].score})
            out[j] = ranked[i].model_copy(update={"score": unit.score})
            st.imported_id = unit.unit_id
            prior = st.result.score_explanation_extra
            st.result.score_explanation_extra = (
                f"{prior}, public_import" if prior else "public_import"
            )
            return out
    return ranked
