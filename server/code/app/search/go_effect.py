"""Follow an update to the field read by the other method in a Go question."""

from __future__ import annotations

import re
from typing import NamedTuple

from server.code.app.search import called_helpers
from server.code.app.search import connectivity as graph
from server.code.app.search.go_evidence import _declaration, _lines
from server.code.app.search.go_method_path import _question, _selectors, receiver_body
from server.code.app.search.related_methods import place_support
from server.code.app.search.state import _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo


class _Update(NamedTuple):
    caller: CodeUnit
    reader: CodeUnit
    target: str
    line: int
    fields: set[str]


def _method(unit: CodeUnit, *, writes: bool = False) -> tuple[str, str] | None:
    if not (decl := _declaration(unit)):
        return None
    # Assigning to a value receiver only changes a copy.
    if writes and not decl[1].startswith(f"func ({decl[0]} *"):
        return None
    if not (method := receiver_body(decl)):
        return None
    receiver, body = method
    # A call inside a returned closure can execute after the observation.
    if re.search(r"\bfunc\(", body):
        return None
    # A multiple assignment can rebind the receiver alongside an indexed
    # target. Accept only selectors and a direct return of the receiver.
    uses = re.sub(rf"\breturn {receiver}(?= ?[;}}])", "return", body)
    return None if re.search(rf"(?<![\w.]){receiver}\b(?!\.)", uses) else method


def _update(caller: CodeUnit, reader: CodeUnit) -> _Update | None:
    if not (a := _method(caller, writes=True)) or not (b := _method(reader)):
        return None
    receiver, source = a
    # Only a direct return of a private method on the same value can
    # justify another read. A field selector may have a different owner.
    pattern = re.compile(rf"\breturn {receiver}\.([a-z]\w*)\(")
    matches = pattern.findall(source)
    if len(matches) != 1:
        return None
    lines = [
        caller.start_line + i
        for i, text in enumerate(_lines(caller))
        if pattern.findall(text) == matches
    ]
    # A field on the left of a multiple assignment is not a read. Take
    # only a value the other method returns or iterates over directly.
    fields = set(re.findall(rf"\b(?:return|range) {b[0]}\.(\w+)\b(?!\()", b[1]))
    if len(lines) != 1 or not fields:
        return None
    target = f"{caller.symbol.rpartition('::')[0]}::{matches[0]}"
    return _Update(caller, reader, target, lines[0], fields)


def _pair(ranked: list[CodeUnit], query: str) -> _Update | None:
    first, second = ranked[:2]
    owner = first.symbol.rpartition("::")[0]
    if (
        first.path != second.path
        or second.symbol.rpartition("::")[0] != owner
        or not (question := _question(" ".join(query.split())))
    ):
        return None
    selectors = _selectors(first, owner, question[0])
    if len(selectors) != 2 or {s[1] for s in selectors} != {
        bare_name(first.symbol),
        bare_name(second.symbol),
    }:
        return None
    updates = [u for u in (_update(first, second), _update(second, first)) if u]
    return updates[0] if len(updates) == 1 else None


async def _effect(
    repo: CodeRepo, org: str, ns: str, model: str, update: _Update, source: str, reader: str
) -> tuple[str, CodeUnit] | None:
    edges = await repo.edges_for_symbols(
        org,
        ns,
        [source],
        direction="callees",
        edge_kinds=["calls"],
        with_revision=True,
        min_confidence=0.8,
        limit=2 * called_helpers._SITES + 1,
    )
    if len(edges) > 2 * called_helpers._SITES:
        raise graph._Gap("edge limit")
    sites = [
        e
        for e in called_helpers._distinct_calls(edges)
        if e["line"] == update.line
        and graph._leaf(e["to_qualified_name"]) == bare_name(update.target)
    ]
    if len(sites) != 1 or sites[0]["to_qualified_name"] != update.target:
        return None
    target = sites[0]["to_symbol_id"]
    ids = [source, reader, target]
    if not target or len(set(ids)) != 3:
        return None
    nodes = await graph._definitions(repo, org, ns, ids, graph._eligible(org, ns, "", ""))
    if nodes.keys() != set(ids) or any(n["path"] != update.caller.path for n in nodes.values()):
        return None
    calls: dict[tuple[str, str], str] = {}
    graph._record(sites, nodes, calls, None)
    if (source, target) not in calls:
        return None
    await graph._verify_files(repo, org, ns, nodes)
    if "scip" in calls.values() and await repo.scip_stale_paths(org, ns, [update.caller.path]):
        raise graph._Gap("stale compiler index")
    helpers = await called_helpers.definition_units(repo, org, ns, model, update.caller, ids, nodes)
    if not helpers:
        return None
    peer, helper = helpers
    if (
        peer.unit_id != update.reader.unit_id
        or peer.body != update.reader.body
        or not graph._owns(nodes[reader], update.reader, first=True)
        or peer.end_line != update.reader.end_line
    ):
        raise graph._Gap("stale seed")
    if not (decl := _method(helper, writes=True)):
        return None
    assigned = re.findall(rf"(?<![\w.]){decl[0]}\.(\w+)\s*=(?!=)", decl[1])
    return (target, helper) if update.fields.intersection(assigned) else None


async def place_go_effect(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    """Keep the public methods ahead of a helper that determines the returned value."""
    if (
        len(st.body_group) != 2
        or tuple(u.unit_id for u in ranked[:2]) != st.body_group
        or st.supporting_ids
        or "called_helpers_ms" in st.work
        or not (update := _pair(ranked, query))
        or any(u.symbol == update.target for u in (*ranked, *duplicates))
        or len(ids := st.ranked_symbols.get(update.caller.unit_id, [])) != 1
        or len(peer := st.ranked_symbols.get(update.reader.unit_id, [])) != 1
    ):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        effect = await _effect(repo, org, ns, st.model, update, ids[0], peer[0])
        if not effect:
            return ranked, frozenset()
        sid, unit = effect
        order = place_support(ranked, [unit], query, fixed=2)
        if order is ranked:
            return ranked, frozenset()
        await graph.annotate_added(repo, org, ns, {sid: order[2]})
        return order, frozenset({unit.unit_id})

    try:
        order, added = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return ranked
    if added:
        st.work["called_helpers"] = 1
        st.result.score_explanation_extra += ", called_helpers=1"
        st.supporting_ids = tuple(added)
    return order
