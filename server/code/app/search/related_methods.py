"""Place a method and the helpers already in its search results together."""

from __future__ import annotations

import re

from server.code.app.search.go_evidence import select_go
from server.code.app.search.priors import query_names_file
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit


def _eligible(st: _SearchState, ranked: list[CodeUnit], query: str) -> bool:
    from server.code.app.search_fanout import FANOUT_MEMBER

    result = st.result
    if (
        not 1 < len(ranked) <= 3 * _POOL
        or ranked[0].via != "both"
        or result.route != "hybrid"
        or result.retrieval_risk != "low"
        or result.abstain
        or result.partial
        or result.pick_confidence
        or result.score_explanation_extra
        or st.shape == "symbol"
        or st.constrained
        or not st.fusion_signals
        or st.reranked
        or st.work.get("rerank_default")
        or st.work.get("pick_failed")
        or st.work.get("symbol_queries")
        or st.intent
        or st.history_rows
        or st.history_units
        or st.history_section
        or st.body_group
        or st.named_method_id
        or FANOUT_MEMBER.get()
        or query_names_file(query)
        or any(u.namespace for u in ranked)
    ):
        return False
    # Preserve the slot of a second name the query resolved. A lower or
    # ambiguous definition takes precedence over any proposed placement.
    return not st.definition_rows or (
        len(st.definition_rows) == 1
        and st.work.get("named_definitions") == 1
        and len(st.definition_rows[0].get("symbol_ids") or ()) == 1
        and str(st.definition_rows[0].get("chunk_id")) in {u.unit_id for u in ranked[:2]}
    )


def _order(ranked: list[CodeUnit], selected: tuple[int, ...], query: str, fixed: int) -> list[int]:
    # Keep the leading result, any resolved name and explicitly mentioned
    # methods on the first page. Leave all other hits in their relative order.
    leaf = re.compile(r"\b\w+\b(?!\.\w)")
    mentioned = set(leaf.findall(query))
    requests = [s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?")]
    requested = set(leaf.findall(" ".join(requests))) if requests else mentioned
    order = list(range(fixed))
    order.extend(i for i in selected if i >= fixed)
    if len(order) > _FIRST_PAGE:
        return []
    order.extend(i for i in range(fixed, len(ranked)) if i not in selected)
    # A two-result page must protect the caller just as a full page does.
    # Keep the decision independent of how deep a cursor retry searches.
    for position, previous in enumerate(order):
        if previous >= _POOL_KEEP or position <= previous:
            continue
        names = mentioned if previous < _FIRST_PAGE <= position else requested
        if bare_name(unnumbered(ranked[previous].symbol)) in names:
            return []
    return order


def place_related(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    """Use existing hits only. Each slot keeps its score and each hit keeps its retrieval ranks."""
    if not ranked or not ranked[0].path.endswith(".go") or not _eligible(st, ranked, query):
        return ranked
    # Resolve the shared question parser here because it imports search.
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search.function_question import _OTHER_SUBJECT, asks_for_wrapper

    query = " ".join(query.split())
    if _OTHER_SUBJECT.search(query):
        return ranked
    selected = select_go(ranked, query, duplicates)
    if not selected:
        return ranked
    for i in selected:
        name = bare_name(ranked[i].symbol)
        if asks_for_named_callers(query, name) or asks_for_wrapper(query, name):
            return ranked
    keys = {(ranked[i].path, ranked[i].symbol) for i in selected}
    if (
        any((u.path, u.symbol) in keys for u in duplicates)
        or len({u.unit_id for u in ranked}) != len(ranked)
        or any(not ranked[i].unit_id for i in selected)
    ):
        return ranked
    fixed = 1
    if st.definition_rows and str(st.definition_rows[0]["chunk_id"]) == ranked[1].unit_id:
        fixed = 2
    order = _order(ranked, selected, query, fixed)
    if not order:
        return ranked
    st.body_group = tuple(ranked[i].unit_id for i in order[:_FIRST_PAGE] if i in selected)
    st.result.score_explanation_extra = f"related_methods={len(selected)}"
    return [
        ranked[j].model_copy(update={"score": ranked[i].score})
        if ranked[i].score != ranked[j].score
        else ranked[j]
        for i, j in enumerate(order)
    ]
