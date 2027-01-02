"""Serving the answer: the page within the token budget, the history section,
the abstention when nothing fused, and the score explanation."""

from __future__ import annotations

from typing import Any

from server.code.app import history as code_history
from server.code.app.search.continued_hit import fit_continuation
from server.code.app.search.go_method_options import fit_method_options
from server.code.app.search.history import _serve_history_anchors
from server.code.app.search.java_documentation import fit_documentation
from server.code.app.search.private_fields import defer_private_fields
from server.code.app.search.private_result import fit_private
from server.code.app.search.resolved_method import fit_called_methods, fit_resolved_method
from server.code.app.search.result_windows import (
    WorkerWindow,
    _excerpt,
    field_group,
    fit_result_windows,
)
from server.code.app.search.routes import _scoped_route
from server.code.app.search.script_assignments import fit_assignments
from server.code.app.search.script_declarations import fit_declaration
from server.code.app.search.script_evidence import factory_page
from server.code.app.search.script_projections import ValidationLines
from server.code.app.search.shared import fill_page
from server.code.app.search.state import _FIRST_PAGE, DeferredSource, _model_name, _SearchState
from server.code.app.search.track import _track
from server.code.app.spans import code_span
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import (
    CodeUnit,
    _card_of,
    budget_units,
    estimate_unit_tokens,
    whole_for_card,
)
from server.code.store.index import CodeRepo
from server.memory.domain.retrieval_calibration import RetrievalCalibration, finalize_abstain


async def _serve_unfused(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    *,
    top_k: int,
    bodies: str,
    abstain_threshold: float,
    token_budget: int,
    track_path: str,
    embedder: Any,
) -> None:
    """Serve history anchors when available. Otherwise abstain on code."""
    if st.history_units:
        await _serve_history_anchors(
            repo, org, ns, st, top_k=top_k, token_budget=token_budget, bodies=bodies
        )
        return

    result, intent, history_section = st.result, st.intent, st.history_section
    constrained, scope, model = st.constrained, st.scope, st.model
    lex_tokens, idfs, qvec = st.lex_tokens, st.idfs, st.qvec
    lexical_rows, vector_rows = st.lexical_rows, st.vector_rows

    if intent is not None and history_section:
        # nothing ranked, but the question was about a change: say what
        # the ledger knows even while abstaining on the code
        if bodies not in ("preview", "paths"):
            history_section = code_history.fit_section_budget(history_section, token_budget)
            result.tokens_returned = int(history_section.get("tokens", 0))
            result.history = history_section
        if history_section.get("prs") or history_section.get("items"):
            result.route = f"history_{intent.kind}"
    result.abstain, result.abstain_code, result.abstain_reason = finalize_abstain(
        top_similarity=None,
        calibration=RetrievalCalibration(0.0, "abstain", 0.0, "no hits"),
        abstain_threshold=abstain_threshold,
        no_match_reason=(
            "no indexed chunk matched the pattern and filters — widen them or grep the working tree"
            if constrained
            else "no strong match in the code index — use grep on the working tree instead"
        ),
    )
    result.retrieval_risk = "abstain"
    if constrained and scope is not None:
        result.route = _scoped_route(result.route, scope)
        result.score_explanation = scope.explain()
    if track_path:
        result.tracked = await _track(
            repo,
            org,
            ns,
            track_path,
            embedder,
            lex_tokens,
            idfs,
            qvec,
            lexical_rows,
            vector_rows,
            served_ids=[],
            model=model,
        )


def _body_group(st: _SearchState, ranked: list[CodeUnit], top_k: int) -> tuple[int, ...]:
    """A partial group cannot displace an earlier result on a shorter page."""
    if group := st.body_group:
        page = ranked[:top_k]
        positions = tuple(i for i, u in enumerate(page) if u.unit_id in group)
        if not all(group) or tuple(page[i].unit_id for i in positions) != group:
            if field_group(page, st.result_windows):
                return tuple(range(len(page)))
            return ()
        return positions
    return ()


def _preserve_direct_sources(
    st: _SearchState,
    ranked: list[CodeUnit],
    top_k: int,
    budget: int,
    question: str,
) -> None:
    """Keep source the reader could afford before the supporting cards moved up."""
    from server.code.app.search.function_question import called_body
    from server.code.app.search.shared import budget_search_page

    if not st.direct_sources:
        return
    original, direct = st.direct_sources
    direct = direct.intersection(u.unit_id for u in original[:top_k])
    result = st.result
    # A window or a numbered preview keeps the full unit's id.
    visible = {
        u.unit_id
        for u in result.units
        if u.body
        and not u.elided
        and (
            not st.option_table_id or u.unit_id not in st.result_windows or u.granularity == "unit"
        )
    }
    if direct <= visible:
        return
    before, _ = budget_search_page(
        original[:top_k],
        budget,
        bodies="auto",
        optional_signatures=result.signature_parts,
        preferred_body=called_body(question, original, page_size=top_k),
    )
    required = {u.unit_id for u in before if u.unit_id in direct and u.body and not u.elided}
    if required <= visible:
        return
    # A body that only the new page could afford must not prevent us
    # from restoring one that fit before the change.
    page = ranked[:top_k]
    group = tuple(i for i, u in enumerate(page) if u.unit_id in required)
    if len(group) != len(required):
        return
    # Try every card first. A shorter prefix can still keep both the
    # source and the order that the next cursor will continue from.
    for size in range(len(page), group[-1], -1):
        units, tokens = budget_search_page(
            page[:size],
            budget,
            bodies="auto",
            optional_signatures=result.signature_parts,
            body_group=group,
        )
        if required <= {u.unit_id for u in units if u.body and not u.elided}:
            result.units, result.tokens_returned = units, tokens
            return


def _option_table(st: _SearchState, card: CodeUnit, original: CodeUnit) -> bool:
    # An options table is an outline. Restore the entire ranked
    # declaration, without treating it as consecutive source lines.
    return (
        bool(st.option_table_id)
        and card.unit_id == st.option_table_id
        and card.unit_id in st.supporting_ids
        and original.kind == "class_skeleton"
        and original.granularity == "unit"
        and not original.elided
        and bool(original.body)
        and _card_of(original) == card
    )


def _deferred_body(
    st: _SearchState,
    ranked: list[CodeUnit],
    question: str,
    preferred: int | None,
    group: tuple[int, ...],
    top_k: int,
) -> DeferredSource | None:
    """Complete the named call or its group before considering a supporting function."""
    from server.code.app.search.function_question import asks_for_behavior_source

    page = st.result.units
    if len(page) != min(len(ranked), top_k):
        return None
    if preferred is not None and page[preferred].elided:
        index = preferred
    elif group:
        missing = [i for i in group if not page[i].body]
        if not missing:
            missing = [i for i, u in enumerate(page) if u.elided and u.unit_id in st.supporting_ids]
        if len(missing) != 1:
            return None
        index = missing[0]
    else:
        return None
    # Check the exact card and price the change before annotations alter its metadata.
    card = page[index]
    original = ranked[index]
    source = (
        original if group and _option_table(st, card, original) else whole_for_card(card, original)
    )
    if (
        source is None
        or source.body.startswith(continuation_prefixes())
        or any(u.path == card.path and u.symbol == card.symbol for u in st.repeated_units)
        or (
            source.kind == "function"
            and retained_source_lines(
                dict(start_line=source.start_line, end_line=source.end_line, content=source.body)
            )
            is None
        )
        or not asks_for_behavior_source(" ".join(question.split()))
    ):
        return None
    return DeferredSource(
        ((card, source),), estimate_unit_tokens(source) - estimate_unit_tokens(card)
    )


def _fit_option_checks(
    st: _SearchState,
    page: list[CodeUnit],
    selection: tuple[list[CodeUnit], int],
    budget: int,
    *,
    defer: bool,
) -> tuple[list[CodeUnit], int] | None:
    """A short page needs the assignments that a visible table can replace."""
    selected, _ = selection
    checks = st.result_windows.get(page[0].unit_id)
    if not isinstance(checks, ValidationLines) or selected[0].granularity != "preview":
        return selection
    table = next((i for i, u in enumerate(selected) if u.unit_id == st.option_table_id), None)
    if table is not None and selected[table].body:
        return selection
    standalone = _excerpt(page[0], checks.without_table)
    if not standalone:
        return None
    validator = min((page[0], standalone), key=estimate_unit_tokens)
    units, used = budget_units([validator, *selected[1:]], budget, body_group=(0,))
    if len(units) != len(selected) or not units[0].body:
        return None
    if defer and table is not None and _option_table(st, selected[table], page[table]):
        # Price the table and its shorter validator together. A failed
        # annotation or an exhausted reserve leaves the assignments intact.
        target = selected.copy()
        target[table] = page[table]
        changes = tuple(
            (unit, source) for unit, source in zip(units, target, strict=True) if unit != source
        )
        st.result.deferred_source = DeferredSource(
            changes, sum(map(estimate_unit_tokens, target)) - used
        )
    return units, used


def _extend_worker(st: _SearchState, ranked: list[CodeUnit], budget: int) -> None:
    """Keep the selected bodies and any space promised to the defaults table."""
    result = st.result
    if result.deferred_source:
        return
    for i, unit in enumerate(result.units):
        window = st.result_windows.get(unit.unit_id)
        if not isinstance(window, WorkerWindow) or unit.granularity not in {"window", "preview"}:
            continue
        if unit.body and (extended := _excerpt(ranked[i], window.through_exit)):
            # A line number on every statement can cost more than the omitted lines.
            source = min((ranked[i], extended), key=estimate_unit_tokens)
            cost = estimate_unit_tokens(source) - estimate_unit_tokens(unit)
            if result.tokens_returned + cost <= budget:
                result.units[i] = source
                result.tokens_returned += cost
        return


async def _fit_group(
    st: _SearchState, page: list[CodeUnit], group: tuple[int, ...], budget: int, *, defer: bool
) -> tuple[list[CodeUnit], int] | None:
    """Try smaller source ranges when the complete bodies do not fit."""
    deadline = st.result.budget
    if deadline is None or deadline.left_ms():
        if st.result_windows:
            selection = fit_result_windows(page, st.result_windows, group, budget)
            if selection and st.option_table_id:
                return _fit_option_checks(st, page, selection, budget, defer=defer)
            return selection
        if st.group_question:
            if page[0].path.endswith(".java") and len(group) in (2, 3, _FIRST_PAGE):
                return fit_documentation(page, group, budget)
            if len(group) == 2:
                return fit_private(page, group, budget)
    if len(group) == 3:
        return await factory_page(page, group, budget, deadline)
    return None


async def _serve_page(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    *,
    top_k: int,
    token_budget: int,
    bodies: str,
    track_path: str,
    embedder: Any,
    question: str = "",
    defer_body: bool = False,
) -> int:
    """Settle the route, pay for the history section, fill the page's
    bodies within the budget and track the named path; returns the
    section's tokens."""
    result, intent, history_section = st.result, st.intent, st.history_section
    constrained, scope, model = st.constrained, st.scope, st.model
    lex_tokens, idfs, qvec = st.lex_tokens, st.idfs, st.qvec
    lexical_rows, vector_rows, history_rows = st.lexical_rows, st.vector_rows, st.history_rows
    if history_rows:
        result.route += "+history"
    # The history section is paid for inside the budget before any body is
    # filled; the route says which intent produced it (trace: history_number /
    # history_phrase) once the section has something to say.
    section_tokens = 0
    if intent is not None and history_section:
        if history_section.get("prs") or history_section.get("items"):
            suffix = result.route[len("hybrid") :] if result.route.startswith("hybrid") else ""
            result.route = f"history_{intent.kind}" + suffix
        if bodies not in ("preview", "paths"):
            history_section = code_history.fit_section_budget(history_section, token_budget)
            section_tokens = int(history_section.get("tokens", 0))
            result.history = history_section
    with code_span("search.bodies", route=result.route):
        from server.code.app.search.function_question import called_body, group_subject
        from server.code.app.search.go_callbacks import CALLBACK_STAGE
        from server.code.app.search_fanout import FANOUT_MEMBER

        prefer = (
            question
            and bodies == "auto"
            and token_budget
            and not FANOUT_MEMBER.get()
            and not result.page_offset
            and not constrained
            and not st.reranked
            and not history_rows
            and not history_section
            and not result.abstain
            # Timing out on optional supporting source does not undo a
            # verified direct call. The reply still discloses the timeout.
            and (
                not result.partial
                or (
                    st.body_group
                    and not result.incomplete_retrieval
                    and result.budget is not None
                    and result.budget.cut == [CALLBACK_STAGE]
                )
            )
        )
        preferred = None
        group: tuple[int, ...] = ()
        if prefer:
            allow_group = (st.body_group or st.named_method_id) and group_subject(
                st.group_question or question,
                ranked[:top_k],
                st.body_group + st.supporting_ids or (st.named_method_id,),
            )
            if allow_group:
                group = _body_group(st, ranked, top_k)
            if (
                allow_group
                and st.named_method_id
                and min(top_k, len(ranked)) > 1
                and ranked[1].unit_id == st.named_method_id
            ):
                preferred = 1
            elif not result.partial:
                preferred = called_body(
                    question, ranked, page_size=top_k, verified_export=st.imported_id
                )
        await fill_page(
            repo,
            org,
            ns,
            result,
            ranked,
            top_k=top_k,
            bodies=bodies,
            token_budget=token_budget,
            section_tokens=section_tokens,
            preferred_body=preferred,
            body_group=group,
        )
        if (
            group
            and len(result.units) == min(len(ranked), top_k)
            and any(
                unit.elided and (i in group or unit.unit_id in st.result_windows)
                for i, unit in enumerate(result.units)
            )
        ):
            if alternative := await _fit_group(
                st, ranked[:top_k], group, token_budget, defer=defer_body
            ):
                result.units, result.tokens_returned = alternative
        elif prefer and preferred is None and not group:
            if (
                alternative := fit_resolved_method(st, ranked, question, token_budget)
                or await fit_method_options(st, ranked, question, token_budget, defer=defer_body)
                or await fit_assignments(st, ranked, question, token_budget)
                or await fit_declaration(st, ranked, question, token_budget)
                or await fit_called_methods(repo, org, ns, st, ranked, question, token_budget)
                or await fit_continuation(st, ranked, question, token_budget)
            ):
                result.units, result.tokens_returned = alternative
        if prefer and st.direct_sources:
            _preserve_direct_sources(st, ranked, top_k, token_budget, question)
        if defer_body and (group or preferred is not None):
            result.deferred_source = result.deferred_source or _deferred_body(
                st, ranked, question, preferred, group, top_k
            )
        elif prefer and defer_body and result.deferred_source is None:
            result.deferred_source = await defer_private_fields(
                st, ranked, question, top_k, token_budget
            )
        if group and st.option_table_id:
            _extend_worker(st, ranked, token_budget)
    if constrained and scope is not None:
        result.route = _scoped_route(result.route, scope)
    if track_path:
        result.tracked = await _track(
            repo,
            org,
            ns,
            track_path,
            embedder,
            lex_tokens,
            idfs,
            qvec,
            lexical_rows,
            vector_rows,
            served_ids=[u.unit_id for u in result.units],
            model=model,
        )
    return section_tokens


def _explain_score(
    st: _SearchState,
    *,
    fusion_kind: str,
    legs_mode: str,
    legs_agree: bool,
    section_tokens: int,
    vector_model: str,
    default_vm: str,
    vec_embedder: Any,
    shortlist_n: int,
) -> None:
    """Write `result.score_explanation`: how the answer was reached, from
    the fusion label through every phase's part, and name the optional lookups the
    deadline cut."""
    if st.result.budget is not None:
        st.result.budget.drop(st.definitions_cut)
        st.result.budget.drop(st.entries_cut)
    result, work, constrained, scope = st.result, st.work, st.constrained, st.scope
    lexical_rows, vector_rows, history_rows = st.lexical_rows, st.vector_rows, st.history_rows
    use_history, history_stats, history_cap = st.use_history, st.history_stats, st.history_cap
    intent, history_section, fuzzy_hit = st.intent, st.history_section, st.fuzzy_hit
    fan_in_explain, fusion_signals = st.fan_in_explain, st.fusion_signals
    kind_explain = st.kind_explain
    # a reranker's order stands for the units it ordered (`ordered_count`), whatever the
    # tie-break swapped
    tiebreak = ("before_rerank" if st.reranked else "applied") if st.tiebreak_applied else ""
    saturation_explain = st.saturation_explain
    if use_history:
        history_explain = (
            f"history:skipped({history_stats['skipped']}, prs={history_stats['n_prs']})"
            if history_stats["skipped"]
            else f"history:{history_stats['prs']} PRs voted"
            f"({history_stats['files']} files, {len(history_rows)} units, cap={history_cap:g})"
        )
    else:
        history_explain = ""
    if intent is not None:
        n_lift = sum(
            1 for a in history_section.get("anchored") or [] if a.get("placed") == "lifted"
        )
        history_explain = (history_explain + ", " if history_explain else "") + (
            f"history_route:{intent.kind}(prs={len(history_section.get('prs') or [])}, "
            f"items={len(history_section.get('items') or [])}, lifted={n_lift}, "
            f"tokens={section_tokens})"
            + (f", skipped={history_section['skipped']}" if history_section.get("skipped") else "")
            + (", failed" if history_section.get("failed") else "")
        )
    result.score_explanation = (
        f"{fusion_kind}(lexical={len(lexical_rows)}, vector={len(vector_rows)}), "
        f"legs={legs_mode}, legs_agree={legs_agree}, fuzzy_symbol={fuzzy_hit}"
        + (
            f", vector_model={_model_name(vec_embedder)}"
            + (f", shortlist={shortlist_n}" if shortlist_n > 0 else "")
            if (vector_model or default_vm)
            else ""
        )
        + (
            f", {scope.explain()}, matched_files={result.matched_files}"
            if constrained and scope is not None
            else ""
        )
        + (", fusion_signals=on" if fusion_signals else "")
        + _work_explain(work)
        + (", " + fan_in_explain if fan_in_explain else "")
        + (", " + kind_explain if kind_explain else "")
        + (", " + history_explain if history_explain else "")
        + (", user_tiebreak=" + tiebreak if tiebreak else "")
        + (", " + saturation_explain if saturation_explain else "")
        + (", " + result.score_explanation_extra if result.score_explanation_extra else "")
    )


def _work_explain(work: dict[str, int]) -> str:
    """score_explanation fragments read off the work counters: the definition leg, a
    long report read by its prose and the long-question trim, whose `tokens_in` then
    counts the prose."""
    out = ""
    for method in ("support", "pagerank", "weighted"):
        if work.get(f"connectivity_{method}"):
            out += f", connectivity={method}"
    if "frame_definitions" in work:
        out += f", frame_definitions={work['frame_definitions']}"
    if "named_definitions" in work:
        out += f", named_definitions={work['named_definitions']}"
    if "literal_definitions" in work:
        out += f", literal_definitions={work['literal_definitions']}"
    if "query_as_sent_tokens_in" in work:
        out += f", query_prose(tokens_as_sent={work['query_as_sent_tokens_in']})"
    if "query_trimmed_tokens_in" in work:
        out += (
            f", query_trimmed(tokens_in={work['query_trimmed_tokens_in']}, "
            f"tokens_used={work.get('query_trimmed_tokens_used', 0)}, "
            f"boilerplate_lines_dropped={work.get('query_trimmed_boilerplate_lines_dropped', 0)})"
        )
    return out
