"""Check a short call path between existing ranked hits before promoting its last step."""

from __future__ import annotations

import asyncio
import re
from itertools import pairwise

from server.code.app.search import connectivity as graph
from server.code.app.search.called_helpers import (
    _SCRIPT,
    _SITES,
    _distinct_calls,
    _source,
    definition_units,
    note_gap,
)
from server.code.app.search.direct_return import bound_return, matches_return, returned_helper
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _QUERY_STOPWORDS, _noise_path, query_names_file
from server.code.app.search.public_import import imported_function
from server.code.app.search.python_configuration import configuration, import_context
from server.code.app.search.ranked_python import source_lines
from server.code.app.search.related_methods import _eligible, _place
from server.code.app.search.script_imports import place_script_imports
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.idents import spelled_names
from server.code.domain.index.state import IndexState
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo


def _exported(parts: tuple[str, ...], seed: CodeUnit, ranked: list[CodeUnit]) -> bool:
    """A package can expose a class defined in a separate module."""
    if not seed.path.endswith(".py") or len(parts) < 3:
        return False
    package, name, method = parts[:-2], parts[-2], parts[-1]
    directory = seed.path.rpartition("/")[0]
    if directory.split("/")[-len(package) :] != list(package) or not seed.symbol.endswith(
        f"::{name}::{method}"
    ):
        return False
    init = directory + "/__init__.py"
    headers = [u for u in ranked[:_POOL_KEEP] if u.path == init and name in u.body]
    if len(headers) != 1 or not (lines := source_lines(headers[0])):
        return False
    try:
        module = imported_function(init, name, {init: "".join(lines)}, {seed.path}, method)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return module == seed.path


def _paths(ranked: list[CodeUnit], query: str, names: set[str]) -> list[tuple[int, ...]]:
    from server.code.app.answer_excerpts import _suffix_length, called_names

    # Keep the first three positions intact. A second hop has to go through
    # a function already in those positions, never another speculative result.
    front = {
        i: called_names(u.body)
        for i, u in enumerate(ranked[:3])
        if u.kind == "function" and u.via == "both" and 0 < len(u.body) <= MAX_BODY_CHARS
    }
    words = {w for w in code_tokens(query) if len(w) >= 4 and w not in _QUERY_STOPWORDS}
    spellings, _ = spelled_names(query, _POOL_KEEP)
    paths: list[tuple[int, ...]] = []
    for start, calls in front.items():
        seed = ranked[start]
        subject = graph._leaf(seed.symbol)
        if subject not in names or _noise_path(seed.path, prose=True):
            continue
        uses = [p for p in spellings if p[-1] == subject]
        if not uses or any(
            _suffix_length(p, seed.symbol) != len(p) and not _exported(p, seed, ranked)
            for p in uses
        ):
            continue
        if any(
            i != start
            and u.kind == "function"
            and graph._leaf(u.symbol) == subject
            and not _noise_path(u.path, prose=True)
            for i, u in enumerate(ranked[:_POOL_KEEP])
        ):
            continue
        for end, unit in enumerate(ranked[:_POOL_KEEP]):
            if end < _FIRST_PAGE or unit.path != seed.path or unit.via != "both":
                continue
            helper = graph._leaf(unit.symbol)
            if not helper.isidentifier() or helper in names or not _source(unit):
                continue
            # A named call inside the helper or repeated use of a helper
            # bearing a query term supplies evidence beyond mere adjacency.
            if helper in calls and called_names(unit.body) & (names - {subject}):
                paths.append((start, end))
            if not words.intersection(code_tokens(helper)):
                continue
            for mid, sites in front.items():
                if (
                    mid != start
                    and ranked[mid].path == seed.path
                    and graph._leaf(ranked[mid].symbol) in calls
                    and helper in sites
                    and ranked[mid].body.count(helper) >= 2
                ):
                    paths.append((start, mid, end))
    return paths


def _call_sites(owner: CodeUnit, name: str, sites: set[int]) -> bool:
    # A parameter or local binding can shadow the module function even
    # when the parser emits a confident edge to it. Require every use of
    # the name in this scope to be a bare call at a recorded line.
    lines = retained_source_lines(
        dict(start_line=owner.start_line, end_line=owner.end_line, content=owner.body)
    )
    word = re.compile(rf"\b{re.escape(name)}\b")
    seen: set[int] = set()
    for number, line in enumerate(lines or [], start=owner.start_line):
        for match in word.finditer(line):
            if (
                number in seen
                or number not in sites
                or line[: match.start()].rstrip().endswith((".", "::", "->"))
                or not line[match.end() :].lstrip().startswith("(")
            ):
                return False
            seen.add(number)
    return seen == sites


async def _verify(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    ids: list[str],
    units: list[CodeUnit],
    *,
    configured: bool = False,
    direct_head: str = "",
) -> bool:
    direct = bool(direct_head)
    # Fetch both tiers in one bounded round. A line with competing targets
    # for the same call cannot justify moving either implementation.
    limit = 2 * _SITES * (len(ids) - 1)
    edges = await repo.edges_for_symbols(
        org,
        ns,
        ids[:-1],
        direction="callees",
        edge_kinds=["calls"],
        with_revision=True,
        with_sites=direct,
        min_confidence=0 if direct else 0.8,
        limit=limit + 1,
    )
    if len(edges) > limit:
        raise graph._Gap("edge limit")
    rows = _distinct_calls(edges)
    if direct and (
        len(rows) != 1 or not await asyncio.to_thread(matches_return, units[0], units[1], edges)
    ):
        return False
    path = []
    for i, (owner, target) in enumerate(pairwise(ids)):
        name = graph._leaf(units[i + 1].symbol)
        sites = [
            e
            for e in rows
            if e["from_symbol_id"] == owner and graph._leaf(e["to_qualified_name"]) == name
        ]
        if (
            not sites
            or any(e["to_symbol_id"] != target for e in sites)
            or not _call_sites(units[i], name, {e["line"] for e in sites})
            or (configured and (len(sites) != 1 or sites[0]["confidence"] != 1))
            or (not configured and i > 0 and len({e["line"] for e in sites}) < 2)
        ):
            return False
        path.extend(sites)
    nodes = await graph._definitions(repo, org, ns, ids, graph._eligible(org, ns, "", ""))
    if nodes.keys() != set(ids):
        return False
    await graph._decorated_starts(repo, org, ns, model, nodes, zip(ids, units, strict=True))
    if any(
        not graph._owns(nodes[sid], u, first=True) or nodes[sid]["end_line"] != u.end_line
        for sid, u in zip(ids, units, strict=True)
    ):
        return False
    calls: dict[tuple[str, str], str] = {}
    if any(e["tier"] not in {"scip", "treesitter"} or e["confidence"] < 0.8 for e in path):
        return False
    graph._record(path, nodes, calls, None)
    if calls.keys() != set(pairwise(ids)):
        return False
    files = await graph._verify_files(repo, org, ns, nodes)
    if "scip" in calls.values() and await repo.scip_stale_paths(
        org, ns, sorted({u.path for u in units})
    ):
        raise graph._Gap("stale compiler index")
    if direct:
        live = await definition_units(repo, org, ns, model, units[0], ids, nodes)
        if not live or live[0].unit_id != units[1].unit_id or live[0].body != units[1].body:
            raise graph._Gap("stale definition")
        return await bound_return(org, ns, direct_head, files, units, edges[0]["line"])
    return True


async def place_ranked_calls(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    # A cursor retry can spell the same question with different whitespace.
    query = " ".join(query.split())
    if (
        not st.ranked_symbols
        or st.work.get("called_helpers_reads")
        or len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
    ):
        return ranked
    if ranked[0].path.endswith(_SCRIPT) and "import" in query:
        placed = await place_script_imports(repo, org, ns, st, ranked, query, duplicates)
        if placed is not ranked or st.work.get("called_helpers_ms") is not None:
            return placed
    context = query
    if ranked[0].path.endswith(".py") and "import " in query and query_names_file(query):
        context = import_context(query)
    if (
        not _eligible(st, ranked, context, fixed=3)
        or not (
            names := called_names(query)
            - _QUERY_STOPWORDS
            - {
                "if",
                "else",
                "while",
                "switch",
                "case",
                "match",
                "catch",
                "except",
                "return",
                "yield",
            }
        )
        or not asks_for_behavior_source(query)
    ):
        return ranked
    candidates = _paths(ranked, query, names) if context == query else []
    configured = configuration(st, ranked, query, duplicates) if not candidates else None
    direct = False
    selected: tuple[int, ...]
    if configured:
        selected = (1, 0, configured.helper)
    elif len(candidates) == 1:
        selected = candidates[0]
    elif (
        not candidates and context == query and (pair := returned_helper(st, ranked, query, names))
    ):
        selected = pair
        direct = True
    else:
        return ranked
    units = [ranked[i] for i in selected]
    if configured:
        units[-1] = configured.definition
    ids = [st.ranked_symbols.get(u.unit_id, []) for u in units]
    # In a behavior request the caller can be part of an example. Keep
    # explicit requests for its definition on the ordinary lookup path.
    subject = re.sub(r"\bcaller(?= (?:invokes|calls|sends|passes|receives)\b)", "it", query)
    subjects = tuple(u.unit_id for u in units)
    if configured:
        # The result method is a subject of the question, not a third graph edge.
        subjects += (ranked[configured.method].unit_id,)
    if (
        any(len(sids) != 1 for sids in ids)
        or len({sids[0] for sids in ids}) != len(ids)
        or any(u.granularity != "unit" or u.elided for u in units)
        or any(
            d.path == u.path and d.symbol == u.symbol
            for d in duplicates
            for u in (units[:2] if configured else units)
        )
        or not group_subject(subject, ranked[:_FIRST_PAGE], subjects)
    ):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        valid = await _verify(
            repo,
            org,
            ns,
            st.model,
            [sids[0] for sids in ids],
            units,
            configured=bool(configured),
            direct_head=pin["git_head"]["value"] if direct else "",
        )
        return ranked, frozenset(u.unit_id for u in units) if valid else frozenset()

    try:
        _, verified = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        note_gap(st, exc)
        return ranked
    if not verified:
        return ranked
    if configured:
        indices = (0, 1, configured.method, configured.helper)
        order = _place(st, ranked, query, duplicates, indices, fixed=2, entry=1)
        if order is not ranked and configured.signature:
            index = next(
                i for i, u in enumerate(order) if u.unit_id == configured.definition.unit_id
            )
            order[index] = order[index].model_copy(update={"signature": configured.signature})
            st.result.signature_parts[configured.definition.unit_id] = configured.parts
        return order
    order = _place(st, ranked, query, duplicates, selected, fixed=_FIRST_PAGE - 1 if direct else 3)
    if order is not ranked:
        st.group_question = subject
    return order
