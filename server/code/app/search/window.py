"""The window after relevance: history anchors, the fan-in order and floor, the
seen-set, per-symbol diversity and per-file saturation."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from itertools import chain

from server.code.api.models_search import CodeDeliveredRange
from server.code.app import fan_in as code_fan_in
from server.code.app import history as code_history
from server.code.app.search import constructors, delivery
from server.code.app.search.called_helpers import _SCRIPT, place_called
from server.code.app.search.command_reference import place_command_reference
from server.code.app.search.factory_export import binds_factory
from server.code.app.search.go_delegation import place_forwarded
from server.code.app.search.go_effect import place_go_effect
from server.code.app.search.go_registrations import place_go_registrations
from server.code.app.search.java_field_readers import place_java_readers
from server.code.app.search.priors import asks_for_tests, query_names_file
from server.code.app.search.public_import import _ranked_export, place_imported
from server.code.app.search.python_behavior import place_python_behavior
from server.code.app.search.python_bound_operations import place_bound_operations
from server.code.app.search.python_callback import place_python_callback
from server.code.app.search.python_protocols import place_python_protocols
from server.code.app.search.python_registry import place_python_registry
from server.code.app.search.python_views import place_python_views
from server.code.app.search.ranked_calls import place_ranked_calls
from server.code.app.search.registration_path import place_registration
from server.code.app.search.related_methods import (
    place_java_context,
    place_python_operations,
    place_related,
)
from server.code.app.search.script_options import uses_options
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.app.spans import code_span, span_attrs
from server.code.domain.focus import PathFocus
from server.code.domain.idents import embedded_idents
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

# The largest code.search page. File decay spreads this prefix at every depth,
# so a later page and a wider retry read one order.
_PAGE_CAP = 25


async def _order_window(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    *,
    query: str,
    top_k: int,
    path_prefix: str,
    sort_by: str,
    min_fan_in: int,
    exclude_unit_ids: list[str] | None,
    focus_paths: list[str] | None = None,
    delivered_ranges: list[CodeDeliveredRange] | None = None,
    allow_constructor: bool = False,
    allow_forwarded: bool = False,
) -> list[CodeUnit]:
    """After relevance: history anchors, the caller's fan-in ordering and
    floor, the seen-set, per-symbol diversity and per-file saturation;
    retains the final order in `result.pool` for continuation pages."""
    result, work, constrained = st.result, st.work, st.constrained
    history_units, history_section = st.history_units, st.history_section
    fan_in_explain = st.fan_in_explain
    first = ranked[0].unit_id if ranked else ""
    # ---- history anchors: the section's PR files rise through the lift
    # shape — a file already in the window stays where the ranking put it, an absent one
    # enters at rank 1, nothing is dropped. Applied AFTER every relevance prior (the
    # kind prior would discount a lifted class skeleton back below the fused units) and
    # before the caller's own ordering (sort_by) and the diversity pass.
    if history_units:
        ranked, history_section["anchored"] = code_history.apply_file_anchors(
            ranked, history_units, top_k
        )

    # ---- dependency order: sort_by='fan_in' ranks the pool
    # by how much of the repo calls each unit and, under a path_prefix, adds the
    # prefix's most-called symbols as candidates so "which symbol under src/X has the
    # most callers" is one call. min_fan_in drops units below the floor. Both run after
    # every relevance signal and before the per-symbol diversity pass; abstention was
    # decided above and is untouched.
    hub_added = 0
    # hub candidates come from the symbol stats, not the predicate: off under a constraint
    if sort_by == "fan_in" and path_prefix and not constrained:
        try:
            with code_span("search.fan_in_hubs") as sp:
                hubs = await code_fan_in.hub_units(repo, org, ns, path_prefix, limit=max(top_k, 5))
                ranked, hub_added = code_fan_in.merge_hubs(ranked, hubs)
                span_attrs(sp, results=hub_added)
        except Exception as e:  # noqa: BLE001 — the pool still sorts
            degradations.partial("code_index", "fan_in_hubs_dropped", e)
            logger.debug("fan-in hub candidates skipped: %s", e)
    if min_fan_in > 0:
        ranked = [u for u in ranked if u.fan_in >= min_fan_in]
    if sort_by == "fan_in":
        ranked = code_fan_in.order_by_fan_in(ranked)
        fan_in_explain = (
            (fan_in_explain or "fan_in=0")
            + ", sort_by=fan_in"
            + (f"(hub_candidates={hub_added})" if hub_added else "")
        )
        # A hub unit in the served page is the materialised answer to "what
        # does the repo call most under this prefix", not a retrieval guess:
        # the abstention verdict on the pool does not apply to it. Disclosed
        # in the calibration text; the risk grade of the pool itself stays.
        if result.abstain and any(u.score == 0 and u.fan_in for u in ranked[:top_k]):
            result.abstain, result.abstain_code = False, ""
            result.abstain_reason = ""
            result.calibration_explanation = (
                (result.calibration_explanation + "; " if result.calibration_explanation else "")
                + f"pool would abstain; served the most-called symbols under {path_prefix} "
                "(materialised fan-in, not a retrieval match)"
            )
            if result.retrieval_risk == "abstain":
                result.retrieval_risk = "medium"

    # ---- diversity: one slot per (path, scope). Oversized functions split
    # into several chunks that rank adjacently and can fill EVERY result
    # slot with the same symbol (observed live: five copies of
    # MergeTreeData::checkAlterIsPossible as the entire top-5). Keep the
    # best-ranked part per unit; leftovers refill trailing slots only if
    # distinct units run out.
    if exclude_unit_ids:
        ranked = _exclude(ranked, exclude_unit_ids, work)
    ranked, distinct, duplicates, refillable = _diverse_window(
        st,
        ranked,
        query,
        top_k,
        allow_constructor=allow_constructor,
        allow_forwarded=allow_forwarded,
    )

    ranked, saturation_explain, resolved = await _spread_files(
        repo,
        org,
        ns,
        st,
        ranked,
        distinct,
        duplicates,
        top_k=top_k,
        path_prefix=path_prefix,
        query=query,
        refillable=refillable,
        allow_forwarded=allow_forwarded,
    )

    # The listwise pick's word is of the ranking it handed in, its first pick first: a
    # window that serves another unit first (an anchor, the seen-set, the fan-in floor or
    # order) carries no word.
    if result.pick_confidence and (not ranked or ranked[0].unit_id != first):
        result.pick_confidence = ""

    ranked = await _focus_window(
        repo,
        org,
        ns,
        st,
        ranked,
        query,
        focus_paths,
        delivered_ranges,
        sort_by,
        min_fan_in,
        allow_forwarded=allow_forwarded,
        refillable=refillable,
        resolved=resolved,
        distinct=distinct,
        duplicates=duplicates,
    )

    if (
        allow_forwarded
        and not refillable
        and not path_prefix
        and ranked
        and ranked[0].path.endswith(_SCRIPT)
    ):
        st.script_parts = duplicates

    st.repeated_units = duplicates
    # Cursor offsets must address the order used for the served page.
    result.pool = ranked[:_POOL_KEEP]
    st.fan_in_explain, st.saturation_explain = fan_in_explain, saturation_explain
    return ranked


async def _spread_files(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    distinct: list[CodeUnit],
    duplicates: list[CodeUnit],
    *,
    top_k: int,
    path_prefix: str,
    query: str,
    refillable: bool,
    allow_forwarded: bool,
) -> tuple[list[CodeUnit], str, list[CodeUnit]]:
    work, result = st.work, st.result
    # ---- per-file saturation (code_search_file_saturation; 0 = off): the 2nd, 3rd...
    # unit from one path decays by decay^excess so a single file cannot fill the window
    # (10.6% of hybrid searches returned every hit from one file). The file's BEST unit
    # is never touched — coherence above lifted it, saturation only spreads the slots
    # behind it — so the top slot cannot move. Counted before the cut whether or not it
    # runs, so an off arm still reports how often the window was saturable. Every unit
    # up to the last one a reranker ordered keeps the place the stages above gave it:
    # the units after it are spread, and with none after it saturation is skipped.
    work["same_path_in_topk"] = _same_path_in_window(ranked, top_k)
    decay = float(settings.code_search_file_saturation)
    saturation_explain = ""
    resolved: list[CodeUnit] = []
    # Decide on the distinct pool. File decay can otherwise split the group.
    if allow_forwarded and not path_prefix and not refillable:
        grouped = place_java_context(st, ranked, query, duplicates)
        if grouped is ranked:
            grouped = place_python_operations(st, ranked, query, duplicates)
        if grouped is ranked:
            grouped = await place_bound_operations(repo, org, ns, st, ranked, query, duplicates)
        if grouped is ranked:
            grouped = place_python_callback(st, ranked, query, duplicates)
        if grouped is not ranked:
            return grouped, "saturation=skipped(related_methods)" if 0.0 < decay < 1.0 else "", []
    if 0.0 < decay < 1.0:
        if allow_forwarded and not refillable:
            resolved = _resolved_units(st, distinct, query)
        # A refill can expose a later named symbol or a high-scoring repeat.
        # Decide locality on the whole distinct prefix and keep repeats behind it.
        skip = _saturation_skip_reason(
            route=result.route,
            path_prefix=path_prefix,
            query=query,
            head=distinct if refillable else ranked[:top_k] + resolved,
        )
        if not skip and _calls_initialism(query, distinct):
            skip = "named_symbol"
        # A reranked repeat fixes every distinct hit even before a later page includes it.
        fixed = _fixed_prefix(st.reranked, chain(distinct, duplicates) if refillable else ranked)
        if not skip and fixed and fixed >= len(ranked):
            skip = "reranked"
        if skip:
            saturation_explain = f"saturation=skipped({skip})"
        else:
            before = ranked
            ranked, moved = _saturate_files(
                ranked, decay, top_k, fixed, distinct_count=len(distinct) if refillable else None
            )
            # Decay spreads the first page. A unit it moves past that page stays in
            # the pool in the order the legs ranked it, so a later page can still
            # reach a file the page already shows. The cut is the page cap, not this
            # request's depth, so a wider retry reads the same order.
            ranked = _keep_window_then_rank(before, ranked, _PAGE_CAP)
            work["saturation_moved"] = moved
            saturation_explain = f"saturation={decay:g}" + ("(below_reranked)" if fixed else "")
    return ranked, saturation_explain, resolved


def _resolved_units(st: _SearchState, distinct: list[CodeUnit], query: str) -> list[CodeUnit]:
    """A short page can end just before the definition the query resolved."""
    rows = st.definition_rows
    if (
        not rows
        or len(rows) != st.work.get("named_definitions")
        or st.result.route != "hybrid"
        or st.result.abstain
        or st.result.partial
        or st.result.pick_confidence
        or st.reranked
        or st.constrained
        or st.history_units
        or st.history_section
        or constructors.named_owner(distinct, query) is not None
    ):
        return []
    # Check the distinct prefix before file decay. A coincidental name
    # further down the ranking must not change the order on a short page.
    ids = {
        str(row["chunk_id"])
        for row in rows
        if row.get("chunk_id") and len(row.get("symbol_ids") or ()) == 1
    }
    resolved = [u for u in distinct[:_FIRST_PAGE] if u.unit_id in ids and not u.namespace]
    if len(resolved) != len(rows) or len(ids) != len(rows) or {u.unit_id for u in resolved} != ids:
        return []
    return resolved


async def _focus_window(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    focus_paths: list[str] | None,
    delivered_ranges: list[CodeDeliveredRange] | None,
    sort_by: str,
    min_fan_in: int,
    *,
    allow_forwarded: bool,
    refillable: bool,
    resolved: list[CodeUnit],
    distinct: list[CodeUnit],
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    if allow_forwarded:
        original = ranked
        ranked = await place_imported(repo, org, ns, st, ranked, query)
        # A cursor retry can expand the prefix that decides file saturation.
        # Keep the ordinary order if a named symbol can change that decision.
        if (
            not refillable
            and ranked
            and ranked[0].path.endswith(".py")
            and not _saturation_skip_reason(
                route=st.result.route, path_prefix=st.result.path_prefix, query=query, head=ranked
            )
        ):
            ranked = await place_python_behavior(repo, org, ns, st, ranked, query, duplicates)
        ranked = place_forwarded(st, ranked, query, duplicates)
        if refillable:
            # On a wider retry the same prefix can acquire a tail of repeated
            # symbols. Only reorder that prefix, without adding or reading hits.
            if ranked is not original or not _stable_prefix(st, distinct, duplicates, query):
                return ranked
            # A busy parser on retry must not move the boundary between pages.
            related = await place_related(st, distinct, query, duplicates, allow_callback=False)
            return ranked if related is distinct else related + ranked[len(distinct) :]
        ranked = await place_called(repo, org, ns, st, ranked, query)
        # A deeper cursor can find a name that turns file saturation off.
        # Place helpers only if the first hit or a resolved name settles that decision
        # or the remaining hits cannot change it.
        if 0.0 < settings.code_search_file_saturation < 1.0 and _saturation_skip_reason(
            route=st.result.route,
            path_prefix=st.result.path_prefix,
            query=query,
            head=ranked[:1] + resolved,
        ) != _saturation_skip_reason(
            route=st.result.route, path_prefix=st.result.path_prefix, query=query, head=ranked
        ):
            return ranked
        related = await place_related(
            st,
            ranked,
            query,
            duplicates,
            verify_factory=lambda owner, unit, helper, method, support: binds_factory(
                repo, org, ns, st, owner, unit, helper, method, support
            ),
        )
        if related is ranked:
            if ranked and ranked[0].path.endswith(".go"):
                choices = await place_go_registrations(repo, org, ns, st, ranked, query, duplicates)
                if choices is not ranked:
                    return choices
            calls = await place_ranked_calls(repo, org, ns, st, ranked, query, duplicates)
            if calls is original:
                calls = place_command_reference(st, calls, query)
            # Preserve the positions visible after file saturation, including
            # a competing public name in another module.
            if calls is original and not st.result.path_prefix:
                calls = place_python_registry(st, calls, query, duplicates)
            if calls is original and calls and calls[0].path.endswith(".java"):
                return await place_java_readers(repo, org, ns, st, calls, query, duplicates)
            if (
                calls is original
                and calls
                and not st.result.path_prefix
                and calls[0].path.endswith(".py")
            ):
                from server.code.app.search.python_factory_handlers import place_factory_handlers

                handlers = await place_factory_handlers(
                    st,
                    calls,
                    query,
                    duplicates,
                    verify=lambda plan: _ranked_export(repo, org, ns, st, plan),
                )
                if handlers is not calls:
                    return handlers
                protocols = await place_python_protocols(
                    repo, org, ns, st, calls, query, duplicates
                )
                if protocols is calls:
                    return place_python_views(st, calls, query, duplicates)
                return protocols
            return calls
        if related[0].path.endswith(".go"):
            return await place_go_effect(repo, org, ns, st, related, query, duplicates)
        return await place_registration(repo, org, ns, st, related, query)
    result, work = st.result, st.work
    # Explicit session context only breaks ties in a plain relevance ranking.
    # Never move a picked unit, named definition, history anchor or exact lookup.
    if (
        (focus_paths or delivered_ranges)
        and sort_by == "score"
        and not min_fan_in
        and not st.constrained
        and st.shape != "symbol"
        and not result.route.startswith("symbol")
        and not result.abstain
        and not result.partial
        and not result.pick_confidence
        and not st.history_units
        and not st.definition_rows
        and not st.reranked
        and not query_names_file(query)
    ):
        focus = PathFocus(focus_paths or [])
        overlap = None
        if delivered_ranges and focus.can_discount(ranked, {r.path for r in delivered_ranges}):
            overlap = await delivery.overlap(repo, org, ns, st, ranked, delivered_ranges)
        ranked, active, covered = focus.near_ties(ranked, overlap)
        if focus_paths:
            work["focus_paths"] = len(set(focus_paths))
            work["focus_swaps"] = active
        if delivered_ranges:
            work["overlap_swaps"] = covered
    return ranked


def _exclude(units: list[CodeUnit], ids: list[str], work: dict[str, int]) -> list[CodeUnit]:
    """Drop the caller's seen-set (app-side, after fusion). Counted in
    retrieval_work.excluded_units so the trace shows how much a repeat
    query was pruned."""
    seen = set(ids)
    kept = [u for u in units if u.unit_id not in seen]
    work["excluded_units"] = work.get("excluded_units", 0) + (len(units) - len(kept))
    return kept


def _stable_prefix(
    st: _SearchState, distinct: list[CodeUnit], duplicates: list[CodeUnit], query: str
) -> bool:
    if constructors.named_owner(distinct, query) is not None:
        return False
    # The distinct prefix has its original scores. Only use it for grouping
    # if the first hit guarantees that file decay was skipped.
    if 0.0 < settings.code_search_file_saturation < 1.0 and not _saturation_skip_reason(
        route=st.result.route, path_prefix="", query=query, head=distinct[:1]
    ):
        return False
    ids = {u.unit_id for u in distinct}
    for u in duplicates:
        if not u.unit_id or u.unit_id in ids or u.namespace:
            return False
        ids.add(u.unit_id)
    return True


def _diverse_window(
    st: _SearchState,
    original: list[CodeUnit],
    query: str,
    top_k: int,
    *,
    allow_constructor: bool,
    allow_forwarded: bool,
) -> tuple[list[CodeUnit], list[CodeUnit], list[CodeUnit], bool]:
    ranked, distinct, duplicates = _diversify(original, top_k)
    refillable = bool(duplicates) and len(distinct) < _POOL_KEEP
    # Both source and location requests can refill the same short pool.
    # Give an explicit constructor the same position for either request.
    if allow_constructor or (refillable and allow_forwarded):
        # Only distinct hits consume positions on the page. Keep the tail
        # visible for the ambiguity checks on both the class and its method.
        complete = distinct + duplicates if duplicates else distinct
        # File decay can lift a later class into the first page. Settle its
        # position once for the entire prefix that survives a refill.
        depth = len(distinct) if refillable else top_k
        placed = constructors.place_constructor(st, complete, query, depth)
        if placed is not complete:
            distinct = placed[: len(distinct)]
            ranked = distinct if len(distinct) >= top_k else placed
    return ranked, distinct, duplicates, refillable


def _diversify(
    ranked: list[CodeUnit], top_k: int
) -> tuple[list[CodeUnit], list[CodeUnit], list[CodeUnit]]:
    """Separate repeated definitions from the prefix shared by all pages."""
    seen: set[tuple[str, str]] = set()
    unique: list[CodeUnit] = []
    dupes: list[CodeUnit] = []
    for u in ranked:
        key = (u.path, u.symbol or f"#{u.start_line}")
        (dupes if key in seen else unique).append(u)
        seen.add(key)
    return (unique if len(unique) >= top_k else unique + dupes), unique, dupes


def _same_path_in_window(ranked: list[CodeUnit], top_k: int) -> int:
    """Units in the top-k window that share a path with an earlier unit in
    it — the slots saturation would touch. 0 = the window is already one
    unit per file and saturation cannot change it."""
    seen: set[str] = set()
    n = 0
    for u in ranked[: max(top_k, 0)]:
        if u.path in seen:
            n += 1
        seen.add(u.path)
    return n


# A leading initialism has no lower-to-upper transition. Require a call
# and an exact match in code so words such as "URLs" stay ordinary prose.
_INITIAL_CALL = re.compile(r"\b([A-Z]{2,}[a-z]{2}[a-zA-Z0-9]*)\((?!e?s\))")


def _calls_initialism(query: str, distinct: list[CodeUnit]) -> bool:
    # A retry can ask for more hits. Check the same distinct prefix at every depth.
    calls = set(_INITIAL_CALL.findall(query))
    return bool(calls) and any(
        u.kind in {"function", "class_skeleton"} and not calls.isdisjoint(u.symbol.split("::"))
        for u in distinct[:_FIRST_PAGE]
    )


def _saturation_skip_reason(
    *, route: str, path_prefix: str, query: str, head: list[CodeUnit] | None = None
) -> str:
    """Where several units of one file ARE the answer, saturation is off:
    a path_prefix scopes the search to a subtree the asker chose; a
    symbol-shaped query asks for one identifier's definition and uses,
    which live together; a test-intent query wants the cases of one test
    file. A natural-language query naming an identifier found in the
    relevance window has the same locality as the symbol route."""
    if path_prefix:
        return "path_prefix"
    if route.startswith("symbol"):
        return "symbol"
    if asks_for_tests(query):
        return "test_intent"
    named = embedded_idents(query)
    if not named or not head:
        return ""
    # A guide heading can repeat an option the first hit passes to a
    # helper. Other named headings still identify the requested source.
    headings: set[str] = set()
    for unit in head:
        parts = (c.lstrip("~") for c in unit.symbol.split("::"))
        if matched := {part for part in parts if part.lower() in named}:
            if unit.kind != "comment_block" or not unit.path.lower().endswith(
                (".md", ".mdx", ".rst")
            ):
                return "named_symbol"
            headings.update(matched)
    if headings and not uses_options(head[0], query, headings):
        return "named_symbol"
    return ""


def _fixed_prefix(reranked: frozenset[str], pool: Iterable[CodeUnit]) -> int:
    """Keep every hit up to the last position the reranker assigned."""
    if not reranked:
        return 0
    return max((i for i, u in enumerate(pool, 1) if u.unit_id in reranked), default=0)


def _keep_window_then_rank(
    before: list[CodeUnit], saturated: list[CodeUnit], top_k: int
) -> list[CodeUnit]:
    """The decayed window, then every other unit in the order the legs ranked it."""
    head = saturated[:top_k]
    shown = {unit.unit_id for unit in head}
    return head + [unit for unit in before if unit.unit_id not in shown]


def _saturate_files(
    ranked: list[CodeUnit],
    decay: float,
    top_k: int,
    fixed: int = 0,
    *,
    distinct_count: int | None = None,
) -> tuple[list[CodeUnit], int]:
    """Multiply the 2nd, 3rd... unit of each path by decay^excess and re-sort (stable,
    so equal scores keep fusion order). Multiplicative and only ever downward on a
    file's non-best units: relevance still decides (additive terms outgrew the usable
    score band), the best unit per file keeps the coherence lift, and the top slot never
    moves. The first `fixed` units keep their place and their scores: they end at the
    last unit a reranker ordered, and it changes no score, so a sort by score would undo
    its order.
    Their files still count for the units after them. Returns the new order and how
    many of the top-k slots changed occupant."""
    seen: dict[str, int] = {}
    out: list[CodeUnit] = []
    for i, u in enumerate(ranked):
        excess = seen.get(u.path, 0)
        seen[u.path] = excess + 1
        if excess and i >= fixed:
            out.append(u.model_copy(update={"score": round(u.score * decay**excess, 6)}))
        else:
            out.append(u)
    boundary = max(fixed, distinct_count) if distinct_count is not None else len(out)
    out[fixed:boundary] = sorted(out[fixed:boundary], key=lambda u: -u.score)
    if boundary < len(out):
        out[boundary:] = sorted(out[boundary:], key=lambda u: -u.score)
    before = [(u.path, u.start_line, u.unit_id) for u in ranked[:top_k]]
    after = [(u.path, u.start_line, u.unit_id) for u in out[:top_k]]
    moved = sum(1 for a, b in zip(before, after, strict=False) if a != b)
    return out, moved
