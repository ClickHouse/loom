"""Lines that register a default option and test it under the same imported key."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import file_declaration_evidence as declarations
from loom.file_passage_terms import _parts
from loom.file_selection import _locations
from loom.file_subjects import named_import
from loom.file_validators import _bindings

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration
    from loom.file_declaration_evidence import EvidenceSpan
    from loom.file_sources import SourceCatalog

_READ = re.compile(
    r"\b(?:(?:consult|check|honor)(?:s|ed)?|reads?|us(?:e|es|ed)|"
    r"appl(?:y|ies|ied)|look(?:s|ed)? up)\b",
    re.I,
)


class Comparison(NamedTuple):
    origin: _Declaration
    spans: tuple[EvidenceSpan, ...]
    reader: _Declaration | None

    @property
    def paths(self) -> tuple[str, str]:
        return self.origin.path, self.spans[0].path


def plan(sources: SourceCatalog, query: str, preview: dict[str, str]) -> Comparison | None:
    named = declarations.named_question(sources, query)
    if not named:
        return None
    owner, (_, left, right) = named
    if (
        owner.kind != "function"
        or owner.tier != "treesitter"
        or not re.search(r"\bdefaults?\b", left, re.I)
        or not _READ.search(right)
    ):
        return None
    # When the registration is visible, the graph must identify its reader.
    if owner.path in preview:
        if preview[owner.path] != owner.qualified.replace("::", ".") or not declarations._supported(
            sources, owner
        ):
            return None
        facts = declarations._keys(sources, owner)
        if not facts:
            return None
        result = Comparison(owner, tuple(f.related for f in facts), None)
    else:
        # A single visible reader can identify the other endpoint directly.
        if len(preview) != 1:
            return None
        path, symbol = next(iter(preview.items()))
        rows = [
            r
            for r in sources.catalog._owners.get(symbol.rpartition(".")[2], ())
            if r.path == path
            and r.tier == "treesitter"
            and r.kind in ("function", "method")
            and r.qualified.replace("::", ".") == symbol
        ]
        if len(rows) != 1:
            return None
        result = Comparison(owner, (declarations._span(rows[0]),), rows[0])
    return result if _locations(query, result.paths) else None


_Result = tuple[tuple[str, tuple[int, ...]], ...]


def _setter(fn: ast.FunctionDef, key: str, query: str) -> tuple[str, tuple[int, ...]] | None:
    # Restrict registration to a direct return of the key and an unchanged option.
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    if (
        len(body) != 1
        or not isinstance(body[0], ast.Return)
        or not isinstance(call := body[0].value, ast.Call)
    ):
        return None
    if not isinstance(call.func, (ast.Name, ast.Attribute)):
        return None
    mentions = sum(isinstance(n, ast.Name) and n.id == key for n in call.args)
    bound = _bindings(fn)
    if mentions != 1 or bound[key] or any(kw.arg is None for kw in call.keywords):
        return None
    context, _, question = query.rpartition(". ")
    report = set(_parts(context))
    request = set(_parts(question))
    defaults = {
        p.arg: p.lineno
        for p, v in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True)
        if isinstance(v, ast.Constant)
        and p.lineno == v.end_lineno
        and bound[p.arg] == 1
        and not report.isdisjoint(_parts(p.arg))
    }
    options = [
        (k, tuple(sorted({defaults[k], call.lineno, kw.lineno})))
        for kw in call.keywords
        if (k := kw.arg)
        and k in defaults
        and isinstance(kw.value, ast.Name)
        and kw.value.id == k
        and kw.lineno == kw.value.end_lineno
    ]
    if len(options) != 1:
        return None
    # A symptom cannot override a question about a different option.
    name = options[0][0]
    names = {p.arg for p in ast.iter_child_nodes(fn.args) if isinstance(p, ast.arg)}
    names.update(kw.arg for kw in call.keywords if kw.arg)
    if any(not request.isdisjoint(_parts(arg)) for arg in names - {name}):
        return None
    return options[0]


def _lookup(value: ast.expr, key: str) -> bool:
    if isinstance(value, ast.Subscript):
        return isinstance(value.slice, ast.Name) and value.slice.id == key
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "get"
        and (
            len(value.args) == 1
            or len(value.args) == 2
            and isinstance(value.args[1], (ast.Tuple, ast.List))
            and not value.args[1].elts
        )
        and not value.keywords
        and isinstance(value.args[0], ast.Name)
        and value.args[0].id == key
    )


def _checks(
    fn: ast.FunctionDef, key: str, option: str, spans: tuple[EvidenceSpan, ...]
) -> Iterator[tuple[int, ...]]:
    bound = _bindings(fn)
    if bound[key]:
        return
    for loop in fn.body:
        if not (
            isinstance(loop, ast.For)
            and _lookup(loop.iter, key)
            and any(span.start_line <= loop.lineno <= span.end_line for span in spans)
        ):
            continue
        names = {
            n.id
            for n in ast.walk(loop.target)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and bound[n.id] == 1
        }
        for stmt in loop.body:
            if not isinstance(stmt, ast.If):
                continue
            tests = stmt.test.values if isinstance(stmt.test, ast.BoolOp) else [stmt.test]
            if any(isinstance(v, ast.Constant) for v in tests[:-1]):
                continue
            for node in tests:
                if (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in names
                    and isinstance(node.slice, ast.Constant)
                    and node.slice.value == option
                    and node.lineno == node.end_lineno == stmt.lineno
                ):
                    yield (fn.lineno, stmt.lineno)


def _readers(tree: ast.Module, comparison: Comparison) -> Iterator[ast.FunctionDef]:
    names = _bindings(tree, namespace_only=True)
    visible = comparison.reader
    scopes: list[ast.Module | ast.ClassDef] = [
        tree,
        *(node for node in tree.body if isinstance(node, ast.ClassDef) and names[node.name] == 1),
    ]
    for scope in scopes:
        bound = names if scope is tree else _bindings(scope, namespace_only=True)
        for method in scope.body:
            if not isinstance(method, ast.FunctionDef) or bound[method.name] != 1:
                continue
            if visible and (method.name, method.lineno, method.end_lineno) != (
                visible.name,
                visible.start,
                visible.end,
            ):
                continue
            if any(
                method.lineno <= span.start_line <= (method.end_lineno or 0)
                for span in comparison.spans
            ):
                yield method


def _find(
    sources: SourceCatalog,
    comparison: Comparison,
    checked: Mapping[str, str],
    query: str,
) -> _Result:
    origin, reader = comparison.origin, comparison.paths[1]
    a, b = ast.parse(checked[origin.path]), ast.parse(checked[reader])
    setters = [
        n
        for n in a.body
        if isinstance(n, ast.FunctionDef)
        and n.lineno == origin.start
        and n.end_lineno == origin.end
        and n.name == origin.name
    ]
    if len(setters) != 1:
        return ()
    fn = setters[0]
    key = fn.name.upper()
    if not named_import(b, reader, origin.path, key, sources.catalog.source_paths):
        return ()
    for tree in (a, b):
        names = _bindings(tree, namespace_only=True)
        if names[key] != 1 or names["*"] or tree is a and names[fn.name] != 1:
            return ()
    found = _setter(fn, key, query)
    if not found:
        return ()
    option, lines = found
    uses = [
        hit
        for method in _readers(b, comparison)
        for hit in _checks(method, key, option, comparison.spans)
    ]
    if len(uses) != 1:
        return ()
    registered, check = (origin.path, lines), (reader, uses[0])
    # Show the new location first. The host already has the other file.
    return (registered, check) if comparison.reader else (check, registered)


def suggest(
    sources: SourceCatalog,
    query: str,
    comparison: Comparison,
    checked: Mapping[str, str],
) -> _Result:
    if (
        not checked
        or sum(len(s.encode()) for s in checked.values()) > 256 * 1024
        or any("\r" in s.replace("\r\n", "") for s in checked.values())
    ):
        return ()
    try:
        result = _find(sources, comparison, checked, query)
    except (ValueError, SyntaxError, OverflowError, RecursionError):
        return ()
    for path, numbers in result:
        lines = checked[path].split("\n")
        raw = [lines[n - 1].strip() for n in numbers]
        if (
            any(not s or not s.replace("\t", " ").isprintable() for s in raw)
            or sum(len(s.encode()) for s in raw) > 124
        ):
            return ()
    return result
