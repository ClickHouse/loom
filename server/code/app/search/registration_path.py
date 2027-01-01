"""Follow a script method that registers itself with a symbol-keyed helper."""

from __future__ import annotations

import asyncio
import re

from server.code.app.search import called_helpers, script_bindings
from server.code.app.search import connectivity as graph
from server.code.app.search.related_methods import _order
from server.code.app.search.script_evidence import _method
from server.code.app.search.state import _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.extract.ts_call_sites import ScriptCalls
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo

_BOUND = re.compile(
    r"""(?<![\w.$])this\[(\w+)\]\s*\(\s*this\.(\w+)\.bind\(this\)\s*,\s*['"]\w+['"]"""
)


def _plain_method(source: ScriptCalls, name: str, start: int, end: int) -> bool:
    """The bound property must be the enclosing method, with no visible replacement."""
    uses = source._occurrences(name.encode())
    if not uses:
        return False
    definitions = 0
    for node in uses:
        if node.type != "property_identifier":
            return False
        prop = node.parent
        if prop.type == "method_definition" and prop.start_byte <= start < end <= prop.end_byte:
            definitions += 1
            continue
        if prop.type == "property_signature":
            continue
        if prop.type != "member_expression" or prop.child_by_field_name("property") != node:
            return False
        use = prop.parent
        if use.type == "call_expression" and use.child_by_field_name("function") == prop:
            continue
        if (
            use.type == "member_expression"
            and start <= use.start_byte < use.end_byte <= end
            and use.parent.type == "call_expression"
            and use.parent.child_by_field_name("function") == use
        ):
            continue
        if use.type == "parenthesized_expression" and use.parent.type == "if_statement":
            continue
        if use.type == "ternary_expression":
            continue
        if use.type == "unary_expression" and use.children[0].type == "typeof":
            continue
        return False
    return definitions == 1


def _steps(root: CodeUnit, data: bytes, key: str) -> list[str]:
    """Use the indexer's receiver checks, including shadowed or reassigned keys."""
    if b"\\u" in data or re.search(rb"\b(?:eval|with)\s*\(", data):
        return []
    pf = parse_typescript(root.path, data)
    if pf.tree is None or pf.tree.root_node.has_error:
        return []
    source = ScriptCalls(pf)
    calls = source.symbol_calls(pf)
    owner, _, name = root.symbol.rpartition("::")
    entry = [
        e
        for e in calls
        if e.from_qualified_name == root.symbol and e.to_qualified_name == f"{owner}::{key}"
    ]
    if len(entry) != 1 or len(entry[0].site_ranges) != 1:
        return []
    edge = entry[0]
    start, end = edge.site_ranges[0]
    bound = _BOUND.match(data[start:end].decode())
    if not bound or bound.groups() != (key, name) or not _plain_method(source, name, start, end):
        return []
    ids = [edge.from_symbol_id, edge.to_symbol_id]
    # An intermediate helper can delegate the actual writes to a second method.
    following = [e for e in calls if e.from_symbol_id == ids[-1]]
    if len(following) == 1 and following[0].to_symbol_id not in ids:
        ids.append(following[0].to_symbol_id)
    return ids if len(set(ids)) == len(ids) else []


async def _helpers(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    root: CodeUnit,
    key: str,
    head: str,
) -> tuple[list[str], list[CodeUnit]]:
    allow = graph._eligible(org, ns, "", "")
    if not allow(root.path):
        return [], []
    files = await repo.file_rows_for_paths(org, ns, [root.path])
    sources = await script_bindings.verified_sources(org, ns, head, files, [root.path])
    if not script_bindings.matching_text(sources, [root]):
        raise graph._Gap("stale seed")
    ids = await asyncio.to_thread(_steps, root, sources[root.path], key)
    if not ids:
        return [], []
    nodes = await graph._definitions(repo, org, ns, ids, allow)
    if len(nodes) != len(ids) or any(n["path"] != root.path for n in nodes.values()):
        raise graph._Gap("stale definition")
    checked = await graph._verify_files(repo, org, ns, nodes)
    if checked[root.path]["blob_sha"] != files[root.path]["blob_sha"]:
        raise graph._Gap("stale definition")
    helpers = await called_helpers.definition_units(repo, org, ns, model, root, ids, nodes)
    if not helpers or not script_bindings.matching_text(sources, helpers):
        raise graph._Gap("stale definition")
    return ids[1:], helpers


async def place_registration(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, ranked: list[CodeUnit], query: str
) -> list[CodeUnit]:
    """Keep the three primary bodies ahead of any helpers responsible for registration."""
    if (
        len(st.body_group) != 3
        or tuple(u.unit_id for u in ranked[:3]) != st.body_group
        or not ranked[0].path.endswith(called_helpers._SCRIPT)
        or "called_helpers_ms" in st.work
    ):
        return ranked
    root = ranked[0]
    matches = _BOUND.findall(_method(root))
    if len(matches) != 1 or matches[0][1] != bare_name(root.symbol):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        ids, helpers = await _helpers(
            repo, org, ns, st.model, root, matches[0][0], pin["git_head"]["value"]
        )
        order = called_helpers._place(ranked, 2, helpers)
        if order is ranked:
            return ranked, frozenset()
        # Run the same named-slot check as the earlier ranking. An added
        # definition has no retrieval rank and inherits its slot's score.
        known = {u.unit_id for u in ranked}
        extra = [u for u in order[3 : 3 + len(ids)] if u.unit_id not in known]
        pool = [*ranked, *extra]
        position = {u.unit_id: i for i, u in enumerate(pool)}
        selected = tuple(position[u.unit_id] for u in helpers)
        slots = _order(pool, selected, query, fixed=3)
        if tuple(slots[3 : 3 + len(ids)]) != selected:
            return ranked, frozenset()
        order = [
            pool[j].model_copy(update={"score": ranked[min(i, len(ranked) - 1)].score})
            if j != i
            else pool[j]
            for i, j in enumerate(slots)
        ]
        await graph.annotate_added(
            repo,
            org,
            ns,
            {
                s: u
                for s, u in zip(ids, order[3 : 3 + len(ids)], strict=True)
                if u.unit_id not in known
            },
        )
        return order, frozenset(u.unit_id for u in helpers)

    try:
        order, added = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return ranked
    if added:
        st.work["called_helpers"] = len(added)
        st.result.score_explanation_extra += f", called_helpers={len(added)}"
    return order
