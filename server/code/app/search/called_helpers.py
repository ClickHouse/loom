"""Short definitions that decide the behavior of one named function."""

from __future__ import annotations

import ast
import re
from typing import Any

from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings
from server.code.app.search.priors import _noise_path, query_names_file
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_calculation import CALLER_LIMIT, calculation_site
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.app.symbol.resolve import _indexed_commit
from server.code.domain.index.state import IndexState
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.observability import degradations

_Row = dict[str, Any]
_Sites = set[tuple[str, int, str]]
# At most three helpers can follow the first result and the definition it names.
_HOPS = 3
_SITES = 12
_BODY_CHARS = 1536
_SCRIPT = (".ts", ".js", ".mjs", ".mts", ".cjs", ".cts")
# Only a bare function, including a type argument list or a call computing
# the first argument to a method. A member's receiver can change its binding.
_RETURN = re.compile(r"\s*return\s+(?:await\s+)?(?:\w+\.\w+\(\s*)?([a-zA-Z_]\w*)\s*\(")
_TYPED = re.compile(r"\s*return\s+(?:await\s+)?([a-zA-Z_]\w*)<[\w.,<>\s&|]{1,256}>\s*\(")
_GUARD = re.compile(r"\s*if\s*\(\s*([a-zA-Z_]\w*)\(\)\s*\)\s*return\b")


def _source(unit: CodeUnit, limit: int = _BODY_CHARS) -> list[str]:
    if unit.kind != "function" or unit.elided or not 0 < len(unit.body) <= limit:
        return []
    return (
        retained_source_lines(
            dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
        )
        or []
    )


def _script_definition(unit: CodeUnit, lines: list[str]) -> bool:
    name = graph._leaf(unit.symbol)
    if not lines or not name.isidentifier() or lines[-1].strip() != "}":
        return False
    prefix = (
        r"(?:export\s+)?(?:async\s+)?function\s+"
        if unit.symbol.count("::") == 1
        else r"(?:(?:public|private|protected)\s+)?(?:static\s+)?(?:override\s+)?(?:async\s+)?"
    )
    return bool(re.match(rf"{prefix}{re.escape(name)}(?:<\w+>)?\(", lines[0].lstrip()))


def _script_sites(unit: CodeUnit, lines: list[str], *, entry: bool = False) -> _Sites:
    if r"\u" in unit.body or not _script_definition(unit, lines):
        return set()
    # A short wrapper has one return. In longer definitions only follow an
    # explicit generic call, whose type arguments can span several lines.
    sites: _Sites = set()
    for i, text in enumerate(lines):
        match = _RETURN.match(text) if not entry or len(lines) == 3 else None
        if not match and not entry:
            match = _GUARD.match(text)
        if not match and "<" in text:
            match = _TYPED.match("".join(lines[i:]))
        # A parameter or local can shadow a same-file declaration even
        # when the graph has just one outgoing edge for this call.
        if match and len(re.findall(rf"\b{re.escape(match[1])}\b", unit.body)) == 1:
            sites.add((unit.symbol, unit.start_line + i, match[1]))
    return sites


def _receives_self(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    args = fn.args.posonlyargs or fn.args.args
    return bool(args and args[0].arg == "self")


def _nested_sites(unit: CodeUnit, lines: list[str]) -> tuple[_Sites, tuple[int, int]] | None:
    """A callback's extent can be inside its parent's chunk with no chunk of its own."""
    owner, _, name = unit.symbol.rpartition("::")
    fn = python_function("".join(lines))
    if not fn or fn.name != name or not _receives_self(fn):
        return None
    children = [n for n in fn.body if isinstance(n, ast.AsyncFunctionDef)]
    if len(children) != 1:
        return None
    child = children[0]
    # The callback must close over this receiver and be invoked in this scope.
    if any(
        isinstance(
            n,
            (
                ast.Global,
                ast.Nonlocal,
                ast.Lambda,
                ast.ClassDef,
                ast.GeneratorExp,
                ast.Yield,
                ast.YieldFrom,
            ),
        )
        or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n not in (fn, child))
        for n in ast.walk(fn)
    ):
        return None
    # A setter stored before scheduling can change the handler through an alias.
    if any(
        namespace_access(n)
        or (
            isinstance(n, ast.Attribute)
            and n.attr
            in {"__getattribute__", "__getattr__", "__setattr__", "__delattr__", "__class__"}
        )
        for n in ast.walk(fn)
    ):
        return None
    bindings = binding_counts(ast.walk(fn))
    if bindings["self"] != 1 or bindings[child.name] != 1 or child.decorator_list:
        return None
    if any(isinstance(n, ast.arg) for n in ast.walk(child)):
        return None
    sites = {
        (unit.symbol, unit.start_line + call.lineno - 1, child.name)
        for call in ast.walk(fn)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == child.name
        and call.lineno > (child.end_lineno or 0)
    }
    if len(sites) != 1:
        return None
    for handler in ast.walk(child):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        for stmt in handler.body:
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Await)
                and isinstance(call := stmt.value.value, ast.Call)
                and isinstance(method := call.func, ast.Attribute)
                and isinstance(method.value, ast.Name)
                and method.value.id == "self"
            ):
                if writes_attribute(ast.walk(fn), {method.attr}):
                    return None
                sites.add(
                    (f"{unit.symbol}::{child.name}", unit.start_line + call.lineno - 1, method.attr)
                )
    if len(sites) != 2 or "::" not in owner or not child.end_lineno:
        return None
    return sites, (unit.start_line + child.lineno - 1, unit.start_line + child.end_lineno - 1)


def _target(st: _SearchState, ranked: list[CodeUnit], query: str) -> int | None:
    if (
        len(st.definition_rows) != 1
        or st.work.get("named_definitions") != 1
        or st.work.get("symbol_queries")
        or st.shape == "symbol"
        or st.result.route != "hybrid"
        or not st.fusion_signals
        or st.constrained
        or st.reranked
        or st.work.get("rerank_default")
        or st.work.get("pick_failed")
        or st.history_units
        or st.history_rows
        or st.history_section
        or st.intent
        or st.result.retrieval_risk != "low"
        or st.result.abstain
        or st.result.partial
        or st.result.pick_confidence
        or st.result.score_explanation_extra
        or not query.endswith("?")
        or query_names_file(query)
        or any(u.namespace for u in ranked)
    ):
        return None
    row = st.definition_rows[0]
    if len(row.get("symbol_ids") or []) != 1 or row["kind"] != "function":
        return None
    # The answer helpers import search, so resolve the shared question parser lazily.
    from server.code.app.search.function_question import named_function
    from server.code.app.search_fanout import FANOUT_MEMBER

    if FANOUT_MEMBER.get():
        return None
    index = named_function([u.symbol for u in ranked[:_FIRST_PAGE]], query)
    if index not in (0, 1) or ranked[index].unit_id != str(row["chunk_id"]):
        return None
    return index


def _site(edge: _Row) -> tuple[str, int, str]:
    return edge["from_qualified_name"], edge["line"], graph._leaf(edge["to_qualified_name"])


def _distinct_calls(rows: list[_Row]) -> list[_Row]:
    """Corroboration from another tier is one call. Keep the compiler freshness check."""
    found: dict[tuple[str, ...], _Row] = {}
    paired: set[tuple[str, ...]] = set()
    for edge in rows:
        key = (
            edge["from_symbol_id"],
            edge["to_symbol_id"],
            edge["path"],
            str(edge["line"]),
            edge["from_qualified_name"],
            edge["to_qualified_name"],
            edge["edge_kind"],
        )
        previous = found.get(key)
        if previous:
            if _indexed_commit(previous["indexed_commit"]) != _indexed_commit(
                edge["indexed_commit"]
            ):
                raise graph._Gap("stale call")
            if key in paired or {previous["tier"], edge["tier"]} != {"treesitter", "scip"}:
                return rows
            paired.add(key)
        if not previous or edge["tier"] == "scip":
            found[key] = edge
    return list(found.values())


async def _steps(
    repo: CodeRepo, org: str, ns: str, root: str, sites: _Sites, nested: bool, *, hops: int = _HOPS
) -> list[_Row]:
    """Read one outgoing list at a time. Beyond the visible calls require a single site."""
    path: list[_Row] = []
    seen = {root}
    source = root
    for hop in range(2 if nested else hops):
        rows = await repo.edges_for_symbols(
            org,
            ns,
            [source],
            direction="callees",
            edge_kinds=["calls"],
            with_revision=True,
            limit=2 * _SITES + 1,
            min_confidence=0.8,
        )
        if len(rows) > 2 * _SITES:
            raise graph._Gap("edge limit")
        rows = _distinct_calls(rows)
        if len(rows) > _SITES:
            raise graph._Gap("edge limit")
        matches = [e for e in rows if _site(e) in sites] if nested or not hop else rows
        if len(matches) != 1:
            return [] if nested else path
        edge = matches[0]
        target = edge["to_symbol_id"]
        if not target or target in seen or edge["from_symbol_id"] != source:
            return []
        path.append(edge)
        seen.add(target)
        source = target
        if not nested and len(rows) > 1:
            break
    return path


def _valid_call(
    edge: _Row, root: CodeUnit, caller: CodeUnit, target: CodeUnit, *, direct: bool
) -> bool:
    if root.path.endswith(".py"):
        owner, _, name = root.symbol.rpartition("::")
        fn = python_function("".join(_source(target)))
        return bool(
            fn
            and target.path == root.path
            and target.symbol == f"{owner}::{fn.name}"
            and fn.name != name
            and (_receives_self(fn) or (direct and fn.decorator_list))
        )
    return (
        target.path.endswith(_SCRIPT)
        and target.symbol.count("::") == 1
        and _script_definition(target, _source(target))
        and edge["confidence"] == 1.0
        and _site(edge) in _script_sites(caller, _source(caller))
    )


async def definition_units(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    root: CodeUnit,
    ids: list[str],
    nodes: dict[str, _Row],
    *,
    caller_limit: int = _BODY_CHARS,
) -> list[CodeUnit]:
    """Check each chunk against its indexed extent, including the caller from fusion."""
    rows = await repo.definition_chunks(
        org, ns, model, [(nodes[s]["path"], nodes[s]["qualified_name"]) for s in ids]
    )
    units = {
        r["symbol_ids"][0]: unit_from_chunk(r) for r in rows if len(r.get("symbol_ids") or []) == 1
    }
    if (
        len(rows) != len(ids)
        or set(units) != set(ids)
        or len({u.unit_id for u in units.values()}) != len(ids)
    ):
        return []
    starts = {(nodes[s]["path"], s, nodes[s]["start_line"]): units[s].start_line for s in ids}
    revisions = {n["path"]: _indexed_commit(n["extent_commit"]) for n in nodes.values()}
    if (
        await repo.function_chunk_starts(org, ns, model, list(starts), revisions=revisions)
        != starts
    ):
        raise graph._Gap("stale definition")
    for sid, u in units.items():
        node = nodes[sid]
        if u.path.endswith(".py") and 0 < u.start_line < node["start_line"]:
            fn = python_function("".join(_source(u)))
            if (
                not fn
                or not fn.decorator_list
                or u.start_line + fn.lineno - 1 != node["start_line"]
            ):
                return []
            node["decorated_start"] = u.start_line
        limit = caller_limit if sid == ids[0] else _BODY_CHARS
        if (
            not graph._owns(node, u, first=True)
            or node["end_line"] != u.end_line
            or not _source(u, limit)
        ):
            return []
    # A publication between fusion and the graph read may have moved the caller.
    seed = units[ids[0]]
    if (
        seed.unit_id != root.unit_id
        or seed.body != root.body
        or not graph._owns(nodes[ids[0]], root, first=True)
        or seed.end_line != root.end_line
    ):
        raise graph._Gap("stale seed")
    helpers = [units[s] for s in ids[1:]]
    if sum(len(u.body) for u in helpers) > _BODY_CHARS:
        return []
    return helpers


async def _bodies(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    root: CodeUnit,
    path: list[_Row],
    known: set[str],
    head: str,
    callback: tuple[int, int] | None,
) -> list[CodeUnit]:
    allow = graph._eligible(org, ns, "", "")
    ids = [path[0]["from_symbol_id"], *(e["to_symbol_id"] for e in path)]
    nodes = await graph._definitions(repo, org, ns, ids, allow)
    if len(nodes) != len(ids) or any(_noise_path(n["path"], prose=True) for n in nodes.values()):
        return []
    calls: dict[tuple[str, str], str] = {}
    graph._record(path, nodes, calls, None)
    if len(calls) != len(path):
        return []
    files = await graph._verify_files(repo, org, ns, nodes)
    compiler = sorted({n["path"] for n in nodes.values()}) if "scip" in calls.values() else []
    if compiler and await repo.scip_stale_paths(org, ns, compiler):
        raise graph._Gap("stale compiler index")
    direct = root.path.endswith(".py") and callback is None
    if callback is not None:
        nested = nodes[ids.pop(1)]
        if not (
            nested["path"] == root.path
            and (nested["start_line"], nested["end_line"]) == callback
            and root.start_line < nested["start_line"] <= nested["end_line"] < root.end_line
            and nested["qualified_name"] == f"{root.symbol}::{_site(path[0])[2]}"
        ):
            return []
    helpers = await definition_units(
        repo, org, ns, model, root, ids, nodes, caller_limit=CALLER_LIMIT if direct else _BODY_CHARS
    )
    if not helpers:
        return []
    caller = root
    for edge, unit in zip(path[-len(helpers) :], helpers, strict=True):
        if not _valid_call(edge, root, caller, unit, direct=direct):
            return []
        caller = unit
    if not await script_bindings.verified(
        org, ns, head, files, [root, *helpers], [edge["line"] for edge in path], direct=direct
    ):
        return []
    await graph.annotate_added(
        repo,
        org,
        ns,
        {s: u for s, u in zip(ids[1:], helpers, strict=True) if u.unit_id not in known},
    )
    return helpers


def _place(ranked: list[CodeUnit], index: int, helpers: list[CodeUnit]) -> list[CodeUnit]:
    if not helpers:
        return ranked
    existing = {(u.path, u.symbol): u for u in ranked}
    keep = ranked[: index + 1]
    score = ranked[min(index + 1, len(ranked) - 1)].score
    added = []
    for helper in helpers:
        unit = existing.get((helper.path, helper.symbol))
        if unit is not None:
            if unit in keep:
                return ranked
            if (
                unit.unit_id != helper.unit_id
                or unit.body != helper.body
                or unit.start_line != helper.start_line
                or unit.end_line != helper.end_line
            ):
                raise graph._Gap("stale definition")
        elif any(u.unit_id == helper.unit_id for u in ranked):
            return ranked
        else:
            unit = helper.model_copy(update={"via": "connectivity"})
        added.append(unit.model_copy(update={"score": score}))
    moved = {u.unit_id for u in added}
    return keep + added + [u for u in ranked[index + 1 :] if u.unit_id not in moved]


def note_gap(st: _SearchState, exc: graph._Gap) -> None:
    degradations.unkeepable()
    if exc.reason == "deadline":
        st.work["called_helpers_deadline"] = 1
        if st.result.budget and not graph.walk_budget_ms(
            st.result.budget.left_ms(), metric="called_helpers"
        ):
            st.result.budget.drop("called helpers")


async def place_called(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, ranked: list[CodeUnit], query: str
) -> list[CodeUnit]:
    """Keep the first result and named function, then show their verified helpers in order."""
    query = " ".join(query.split())
    index = _target(st, ranked, query)
    direct = None
    if index is None:
        if not (direct := calculation_site(st, ranked, query)):
            return ranked
        index = 0
    root = ranked[index]
    nested = root.path.endswith(".py")
    if not (nested or root.path.endswith(_SCRIPT)):
        return ranked
    lines = _source(root)
    callback = None
    if direct:
        sites = {direct.site}
    elif nested:
        if not (match := _nested_sites(root, lines)):
            return ranked
        sites, callback = match
    else:
        sites = _script_sites(root, lines, entry=True)
    if not sites:
        return ranked

    # A failed walk still leaves the named method more useful than its own outline.
    if (
        index == 1
        and ranked[0].kind == "class_skeleton"
        and ranked[0].path == root.path
        and ranked[0].symbol == root.symbol.rpartition("::")[0]
    ):
        st.named_method_id = root.unit_id

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        sid = (
            st.ranked_symbols[root.unit_id][0] if direct else st.definition_rows[0]["symbol_ids"][0]
        )
        steps = await _steps(
            repo, org, ns, sid, sites, nested and not direct, hops=1 if direct else _HOPS
        )
        helpers = (
            await _bodies(
                repo,
                org,
                ns,
                st.model,
                root,
                steps,
                {u.unit_id for u in ranked},
                pin["git_head"]["value"],
                callback,
            )
            if steps
            else []
        )
        after = direct.after if direct else index
        return _place(ranked, after, helpers), frozenset(u.unit_id for u in helpers)

    try:
        order, added = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        note_gap(st, exc)
        return ranked
    if order is not ranked:
        if direct:
            st.group_question = direct.subject
            st.body_group = tuple(
                order[i].unit_id for i in sorted({0, direct.after, direct.after + 1})
            )
        else:
            st.body_group = tuple(u.unit_id for u in order[index : index + 1 + len(added)])
        st.work.update(called_helpers=len(added), called_helper_start=index)
        st.result.score_explanation_extra = f"called_helpers={len(added)}"
    return order
