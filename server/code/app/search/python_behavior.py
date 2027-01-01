"""Keep the Python code that interprets a marker or generates a special method."""

from __future__ import annotations

import ast
import re

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit

# Only inspect a few functions, even if a module uses one marker throughout.
_MAX_FUNCTIONS = 6  # not a setting: a per-request bound on parsing
_LOOKUP = re.compile(
    r"\b(?:where|locate|find|files?|paths?|callers|references?|signatures?)\b", re.I
)
_OPTION = re.compile(r"[(,]\s*([a-z]\w*)\s*=(?!=)")
_CALL = re.compile(r"(?<![\w.:>])([a-z]\w*)\s*\(")


def _target(query: str, head: list[CodeUnit]) -> tuple[str, str] | None:
    """A qualified marker or an option also called as a bare function."""
    if "?" not in query or _LOOKUP.search(query) or not asks_for_implementation(query):
        return None
    names, _ = spelled_names(query, _MAX_NAMES + 1)
    if len(names) > _MAX_NAMES:
        return None
    markers = [p for p in names if len(p) > 1 and p[-1].isupper()]
    methods = set(_OPTION.findall(query)).intersection(_CALL.findall(query))
    if len(markers) + len(methods) != 1:
        return None
    # The answer helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers

    public = {bare_name(u.symbol): u for u in head if u.kind == "function" and u.via == "both"}
    if markers:
        marker = markers[0]
        if not asks_about_behavior(query) or asks_for_named_callers(query, marker[-1]):
            return None
        # The public API can live in a different file from its marker check.
        others = {p[-1] for p in names if p[:-1] == marker[:-1] and p != marker}
        owners = {word for u in public.values() for word in re.findall(r"\w+", u.symbol)}
        if marker[-2] in owners and not others.isdisjoint(public):
            return marker[-1], ""
    else:
        method = methods.pop()
        special = f"__{method}__"
        if (
            re.search(r"\b(?:what|which|how|why)\b", query, re.I)
            and not asks_for_named_callers(query, method)
            and any(
                p[-1] in public and special in public[p[-1]].body[:MAX_BODY_CHARS] for p in names
            )
        ):
            return special, method
    return None


def _identity_check(fn: ast.FunctionDef, name: str) -> bool:
    """Ignore comments, prose and checks inside a different function."""
    nodes = py_member_reads._binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    if any(isinstance(a, ast.arg) and a.arg == name for a in ast.iter_child_nodes(fn.args)):
        return False
    for node in nodes:
        match node:
            case ast.Name(id=bound, ctx=ast.Store() | ast.Del()) if bound == name:
                return False
            case ast.alias() if (node.asname or node.name) == name:
                return False
            case ast.FunctionDef() | ast.ClassDef() | ast.ExceptHandler() if node.name == name:
                return False
    return any(
        isinstance(n, ast.Compare)
        and len(n.ops) == 1
        and isinstance(n.ops[0], ast.Is | ast.IsNot)
        and any(isinstance(side, ast.Name) and side.id == name for side in (n.left, *n.comparators))
        for n in nodes
    )


def _method_part(fn: ast.FunctionDef, name: str) -> str:
    """A factory returns a generated definition or the nested function it wraps."""
    last = fn.body[-1]
    if not isinstance(last, ast.Return):
        return ""
    value = last.value
    if isinstance(value, ast.Name) and value.id == name:
        wrappers = [s for s in fn.body if isinstance(s, ast.FunctionDef) and s.name == name]
        return "wrapper" if len(wrappers) == 1 else ""
    parts = value.elts if isinstance(value, ast.Tuple) else [value]
    returned = {item.id for item in parts if isinstance(item, ast.Name)}
    for stmt in fn.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in returned for t in stmt.targets
        ):
            source = stmt.value
        elif stmt is last and value is not None:
            source = value
        else:
            continue
        if isinstance(source, ast.JoinedStr) and source.values:
            source = source.values[0]
        if isinstance(source, ast.Constant) and isinstance(source.value, str):
            header = source.value.partition("\n")[0]
            if header.startswith(f"def {name}(") and ")" in header and header.endswith(":"):
                return "template"
    return ""


def _sources(ranked: list[CodeUnit], name: str, method: str) -> list[int]:
    # File saturation can push both helpers past the cursor cutoff. Bound
    # the candidates by their original retrieval ranks, before that decay.
    paths = {
        u.path
        for u in ranked[:_FIRST_PAGE]
        if u.kind == "function"
        and u.via == "both"
        and u.path.endswith(".py")
        and not (
            _noise_path(u.path, prose=True)
            or is_vendored(u.path)
            or is_ci_or_docs_path(u.path)
            or is_generated_file(u.path)
        )
    }
    found: dict[str, int] = {}
    parsed = 0
    for i, u in enumerate(ranked):
        if (
            u.path not in paths
            or u.kind != "function"
            or u.elided
            or u.granularity != "unit"
            or u.start_line < 1
            or not (0 < u.vector_rank <= _POOL_KEEP or 0 < u.lexical_rank <= _POOL_KEEP)
            or len(u.body) > MAX_BODY_CHARS
            or name not in u.body
            or u.symbol.partition("::")[0] != module_scope(u.path)
            or not u.symbol.partition("::")[2].isidentifier()
            or (method and method not in bare_name(u.symbol).split("_"))
        ):
            continue
        parsed += 1
        if parsed > _MAX_FUNCTIONS:
            return []
        lines = retained_source_lines(
            dict(content=u.body, start_line=u.start_line, end_line=u.end_line)
        )
        fn = python_function("".join(lines or ()))
        if not isinstance(fn, ast.FunctionDef) or fn.name != bare_name(u.symbol) or fn.name == name:
            continue
        if method:
            role = _method_part(fn, name)
        else:
            role = "check" if _identity_check(fn, name) else ""
        if role:
            if role in found:
                return []
            found[role] = i
    if method:
        if "template" in found and "wrapper" in found:
            a, b = found["template"], found["wrapper"]
            if ranked[a].path == ranked[b].path == ranked[0].path and ranked[a].via == "both":
                return [a, b]
    elif "check" in found and ranked[found["check"]].via == "both":
        return [found["check"]]
    return []


def place_python_behavior(st: _SearchState, ranked: list[CodeUnit], query: str) -> list[CodeUnit]:
    """Keep the leader, slot scores and one cursor order for every page size."""
    if (
        len(ranked) <= _FIRST_PAGE
        or st.result.route != "hybrid"
        or st.result.pick_confidence
        or not ranked[0].path.endswith(".py")
        or ranked[0].via != "both"
        or not st.fusion_signals
        or st.constrained
        or st.shape == "symbol"
        or st.reranked
        or st.definition_rows
        or st.history_units
        or st.history_section
        or st.result.score_explanation_extra
        or st.result.abstain
        or st.result.partial
        or any(u.namespace or u.via == "definition" for u in ranked)
    ):
        return ranked
    target = _target(query, ranked[:_FIRST_PAGE])
    if not target or not (selected := _sources(ranked, *target)) or 0 in selected:
        return ranked
    # A package qualifier alone does not name a function of the same spelling.
    mentioned = set(re.findall(r"\b\w+\b(?!\.\w)", query.casefold()))
    order = list(range(len(ranked)))
    if len(selected) == 1:
        j = selected[0]
        if j < _FIRST_PAGE:
            return ranked
        for i in range(1, _FIRST_PAGE):
            u = ranked[i]
            if (
                u.path == ranked[j].path
                and u.kind == "function"
                and u.symbol.count("::") == 1
                and bare_name(u.symbol).casefold() not in mentioned
            ):
                order[i], order[j] = j, i
                break
        else:
            return ranked
        st.result.score_explanation_extra = "sentinel"
    else:
        if max(selected) <= len(selected):
            return ranked
        order = [0, *selected, *(i for i in order[1:] if i not in selected)]
        displaced = set(range(_FIRST_PAGE)).difference(order[:_FIRST_PAGE])
        if any(bare_name(ranked[i].symbol).casefold() in mentioned for i in displaced):
            return ranked
        st.result.score_explanation_extra = "generated_method"
    return [
        ranked[j].model_copy(update={"score": ranked[i].score})
        if ranked[i].score != ranked[j].score
        else ranked[j]
        for i, j in enumerate(order)
    ]
