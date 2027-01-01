"""Fused rows to ranked units: provenance, then every relevance prior in order,
the personal tie-break and the rerank."""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any

from server.code.app import fan_in as code_fan_in
from server.code.app.search.connectivity import directed_request, rank_connected
from server.code.app.search.definitions import _held_definitions, _place_definitions
from server.code.app.search.entries import EntryPrior, entry_prior, lead_units
from server.code.app.search.fusion import _extra_via_labels, leg_provenance
from server.code.app.search.navigation import source_picks
from server.code.app.search.preview import preview_source_path
from server.code.app.search.priors import (
    _apply_fusion_signals,
    _apply_kind_prior,
    _apply_outcome_boost,
    _catalogue_penalty,
    _function_report,
    _generated_penalty,
    _kind_prior_table,
    _noise_path,
    _prose_penalty,
    _user_tiebreak,
    preview_caller_boost_allowed,
)
from server.code.app.search.rerank import _rerank_plan, _rerank_stage
from server.code.app.search.state import _SearchState
from server.code.app.search.stem_files import (
    include_definitions,
    lead_definitions,
    stem_definitions,
)
from server.code.app.search.window import _diversify
from server.code.app.spans import code_span, span_attrs
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.memory.domain.rerank_names import BUILTIN_PICK
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


def _preview_leaders(ranked: list[CodeUnit], top_k: int) -> list[CodeUnit]:
    """Only a file's best match can earn a caller boost for its opening."""
    seen: set[str] = set()
    leaders = []
    for unit in ranked:
        if unit.path in seen:
            continue
        seen.add(unit.path)
        if (
            unit.via == "both"
            and 0 < unit.lexical_rank <= top_k
            and 0 < unit.vector_rank <= top_k
            and not _noise_path(unit.path)
            and preview_source_path(unit.path)
        ):
            leaders.append(unit)
    # A boost to the first result alone cannot improve the order.
    if len(leaders) == 1 and leaders[0] is ranked[0]:
        return []
    return leaders


async def _preview_prior(
    repo: CodeRepo,
    org: str,
    ns: str,
    ranked: list[CodeUnit],
    symbol_ids_of: dict[str, list[str]],
    top_k: int,
    cap: float,
) -> str:
    leaders = _preview_leaders(ranked, top_k)
    if not leaders:
        return ""
    with code_span("search.fan_in") as sp:
        count = await code_fan_in.annotate_units(repo, org, ns, leaders, symbol_ids_of)
        span_attrs(sp, results=count)
    if count:
        most = max(u.fan_in for u in leaders)
        for u in leaders:
            if u.fan_in:
                u.score = round(u.score * code_fan_in.prior_factor(u.fan_in, most, cap), 6)
        ranked.sort(key=lambda u: -u.score)
    return f"fan_in={count}(preview_leaders={len(leaders)},prior_cap={cap:g})"


def _fused_units(st: _SearchState, fused: list[tuple[dict[str, Any], float]]) -> list[CodeUnit]:
    lexical_rows, vector_rows, history_rows = st.lexical_rows, st.vector_rows, st.history_rows
    card_rows, concept_rows, hyde_rows = st.card_rows, st.concept_rows, st.hyde_rows
    # Provenance BEFORE anchoring and the fusion priors reorder anything:
    # which leg found each chunk and where that leg ranked it.
    prov = leg_provenance(lexical_rows, vector_rows)
    only = _extra_via_labels(prov, history_rows, card_rows, concept_rows, hyde_rows)
    ranked = []
    for row, score in fused:
        u = unit_from_chunk(row, score=score)
        u.via, u.lexical_rank, u.vector_rank = prov.get(u.unit_id, (only.get(u.unit_id, ""), 0, 0))
        ranked.append(u)
    return ranked


async def _pool_fan_in(
    repo: CodeRepo,
    org: str,
    ns: str,
    units: list[CodeUnit],
    symbols: dict[str, list[str]],
    cap: float,
    promoted: Collection[str],
) -> str:
    """Read caller counts once, giving promoted units priority under the symbol cap."""
    if promoted:
        units = sorted(units, key=lambda unit: unit.unit_id not in promoted)
    with code_span("search.fan_in") as sp:
        count = await code_fan_in.annotate_units(repo, org, ns, units, symbols)
        span_attrs(sp, results=count)
    if cap > 0:
        return f"fan_in={count}(prior_cap={cap:g})"
    return f"fan_in={count}" if count else ""


async def _rank_units(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    fused: list[tuple[dict[str, Any], float]],
    *,
    query: str,
    rerank_query: str,
    top_k: int,
    min_fan_in: int,
    sort_by: str,
    kind_prior: str | None,
    connectivity: str,
    allow_directed: bool,
    exclude_unit_ids: list[str] | None,
    path_prefix: str,
    risk_prefetch: Any,
    rerank_endpoint: str,
    user_recent_dirs: list[str] | None,
    preview: bool,
    allow_source_pick: bool,
) -> list[CodeUnit]:
    """Turn the fused rows into units and apply the relevance priors in
    order: provenance, fan-in, fusion signals, kind prior, outcome boost, the personal
    tie-break, rerank, and last the named definitions' place (before the rerank when it
    is the listwise pick). A plain preview applies fan-in to file leaders after
    the outcome boost. The priors read `query`, the text the legs searched with; a
    reranker reads `rerank_query`, the query as sent, pasted code included. Their
    explanation parts land on `st`."""
    work, constrained, shape, history_units = st.work, st.constrained, st.shape, st.history_units
    prose = not constrained and shape != "symbol"
    ranked = _fused_units(st, fused)
    rerank_plan = _rerank_plan(rerank_endpoint, ranked, work, prose=prose, issue=shape == "issue")
    # the named definitions no other leg found: annotated with the pool, placed last
    held = _held_definitions(st.definition_rows, ranked)
    # chunk -> the symbols it defines (a function chunk carries one); the fan-in
    # annotation below maps through it
    symbol_ids_of = {
        str(row.get("chunk_id") or ""): [str(s) for s in (row.get("symbol_ids") or [])]
        for row in (*(row for row, _ in fused), *st.definition_rows)
    }
    st.ranked_symbols = symbol_ids_of

    kind_table = _kind_prior_table(kind_prior)
    stems = {}
    if (
        ranked
        and prose
        and st.run_lexical
        and settings.code_fusion_signals
        and not path_prefix
        and sort_by == "score"
        and not min_fan_in
        and not rerank_plan[0]
        and connectivity == "off"
        and not exclude_unit_ids
        and not _function_report(kind_table, code_tokens(query))
    ):
        stems = await stem_definitions(repo, org, ns, st, query)
        include_definitions(stems, ranked, symbol_ids_of)
    prior_cap = max(float(settings.code_fan_in_prior_cap), 0.0)
    # Previews look up only file leaders after the outcome boost.
    file_prior = preview and not rerank_plan[0] and connectivity == "off"
    fan_in_explain = ""
    if ranked and not file_prior:
        fan_in_explain = await _pool_fan_in(
            repo, org, ns, ranked + held, symbol_ids_of, prior_cap, stems
        )

    # ---- fusion rank priors: path-noise penalty, query<->path stem affinity, file
    # coherence. Applied to RRF scores BEFORE the outcome boost so both stay
    # multiplicative-capped priors under relevance; calibration already ran on the raw
    # fusion, so abstention is unaffected.
    ranked, entries = await _fusion_stage(
        repo,
        org,
        ns,
        st,
        ranked,
        query,
        prose=prose,
        path_prefix=path_prefix,
        by_score=sort_by == "score" and not min_fan_in,
        file_preview=file_prior,
        prior_cap=0.0 if file_prior else prior_cap,
    )

    # ---- chunk-kind prior (default `flat`): the implementing
    # unit outranks the header that mentions it. Multiplicative, bounded to [0.6, 1.15],
    # skipped when the query names a file or asks about tests; structural phrasing ("the
    # class that ...") prefers the named kind. Under `functions_first` a long question is
    # ranked functions first, unless the rerank seam below has a reranker to call.
    kind_explain = ""
    if kind_table is not None:
        ranked, kind_explain = _apply_kind_prior(
            ranked, query, kind_table, reranked=bool(rerank_plan[0])
        )
    connected = connectivity != "off" and sort_by == "score" and not min_fan_in
    request = (
        directed_request(query, ranked + held)
        if connected
        and allow_directed
        and prose
        and not (
            rerank_plan[0]
            or history_units
            or st.history_section
            or st.result.abstain
            or st.result.partial
        )
        else None
    )
    if stems:
        ranked = lead_definitions(stems, ranked)
    if risk_prefetch is not None and not request:  # The path reads run beside what follows
        # with the definitions where they are served, whatever the stages below reorder
        head = _place_definitions(ranked, held, st.definition_rows)
        risk_prefetch.start(_diversify(head, top_k)[0] + history_units)

    # ---- outcome-driven boost (automatic): units that
    # agents actually opened/used rank above units they grep past. Capped
    # multiplicatively so signal can never outrank relevance, decaying with
    # a 14-day half-life so stale popularity fades. Mirrors the memory
    # plane's reinforcement design.
    try:
        signals = await repo.unit_signals(org, ns, [u.unit_id for u in ranked[:100]])
        if signals:
            ranked = _apply_outcome_boost(ranked, signals)
    except Exception as e:  # noqa: BLE001 — ranking signal is best-effort
        degradations.partial("code_index", "outcome_boost_dropped", e)
        logger.debug("outcome boost skipped: %s", e)

    if (
        file_prior
        and st.fusion_signals
        and prior_cap
        and not st.definition_rows
        and preview_caller_boost_allowed(query, kind_table)
    ):
        fan_in_explain = await _preview_prior(
            repo, org, ns, ranked, symbol_ids_of, top_k, prior_cap
        )

    # ---- personalization tie-break: before the rerank, whose order says nothing
    # about the score gap the tie-break reads
    tiebreak_applied = False
    if user_recent_dirs:
        ranked, tiebreak_applied = _user_tiebreak(ranked, user_recent_dirs)

    # ---- rerank seam: optional cross-encoder pass over the fused head (the
    # request's endpoint: the top 50; the deployment's kind-gated default: its own top;
    # builtin:local scores at most the first 30 of what it is handed) via the rerank
    # service (builtin:openai / builtin:cohere / builtin:local / operator endpoint).
    # Fail-open: any error keeps the fused order. Under a request budget it is skipped or
    # cut at what is left (rerank.py). The named definitions take their place with it.
    ranked = await _rerank_and_place(
        rerank_plan,
        rerank_query,
        ranked,
        held,
        st,
        org=org,
        allow_source_pick=allow_source_pick and not constrained and not history_units,
    )

    st.fan_in_explain = fan_in_explain
    st.kind_explain, st.tiebreak_applied = kind_explain, tiebreak_applied
    if connected:
        ranked = await rank_connected(
            repo,
            org,
            ns,
            st,
            ranked,
            symbol_ids_of,
            query=query,
            method=connectivity,
            path_prefix=path_prefix,
            request=request,
            exclude_unit_ids=exclude_unit_ids,
        )
        if risk_prefetch is not None and request:
            # A route can bring several new paths. Read the final head in one batch.
            risk_prefetch.start(_diversify(ranked, top_k)[0])
    if entries.lead and not st.reranked:
        return lead_units(entries.lead, [*entries.extra, *ranked])
    return ranked


async def _fusion_stage(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    *,
    prose: bool,
    path_prefix: str,
    by_score: bool,
    file_preview: bool,
    prior_cap: float,
) -> tuple[list[CodeUnit], EntryPrior]:
    """Only unconstrained searches by score can introduce a package entry."""
    st.fusion_signals = settings.code_fusion_signals
    entries = EntryPrior()
    if st.fusion_signals:
        if prose and not path_prefix and by_score:
            entries = await entry_prior(repo, org, ns, st, query, ranked)
        ranked = _apply_fusion_signals(
            ranked,
            query,
            prior_cap=prior_cap,
            catalogue_penalty=_catalogue_penalty(st.work, prose=prose),
            prose_penalty=_prose_penalty(eligible=prose),
            generated_penalty=_generated_penalty(eligible=prose),
            prose=prose and not path_prefix,
            file_preview=file_preview,
            entry_paths=entries.paths,
        )
    return ranked, entries


async def _rerank_and_place(
    plan: tuple[str, int, int, Any],
    query: str,
    ranked: list[CodeUnit],
    held: list[CodeUnit],
    st: _SearchState,
    *,
    org: str,
    allow_source_pick: bool,
) -> list[CodeUnit]:
    """The rerank stage and the named definitions' place. The definitions go in after
    every stage that orders the ranking: the priors and the tie-break decide on a score
    gap, and a definition level with the first unit has none; one a reranker read is
    served after the reranker's first unit too. The listwise pick is the one stage that
    reads them: they are placed before it, as candidates, and its picks are served ahead
    of them."""
    pick = plan[0] == BUILTIN_PICK
    if pick:
        ranked = _place_definitions(ranked, held, st.definition_rows)
        result = st.result
        if (
            allow_source_pick
            and not result.abstain
            and not result.partial
            and result.retrieval_risk == "low"
            and not st.definition_rows
            and (picks := source_picks(query, ranked))
        ):
            st.reranked = frozenset(u.unit_id for u in picks)
            st.work["source_picks"] = len(picks)
            prior = result.score_explanation_extra
            extra = f"source_picks={len(picks)}"
            result.score_explanation_extra = f"{prior}, {extra}" if prior else extra
            return picks + [u for u in ranked if u.unit_id not in st.reranked]
    ranked, st.reranked = await _rerank_stage(plan, query, ranked, st.work, st.result, org=org)
    st.picker = plan[3]
    return ranked if pick else _place_definitions(ranked, held, st.definition_rows)
