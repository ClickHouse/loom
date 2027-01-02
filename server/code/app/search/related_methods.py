"""Place a method and the helpers already in its search results together."""

from __future__ import annotations

import re

from server.code.app.search.called_helpers import _SCRIPT
from server.code.app.search.called_helpers import _place as _insert
from server.code.app.search.emitted_hook import select_emitted_hook
from server.code.app.search.factory_member import VerifyFactory, select_decorator
from server.code.app.search.failure_source import select_failure
from server.code.app.search.go_arguments import select_go_arguments
from server.code.app.search.go_callbacks import extend_callback
from server.code.app.search.go_context import select_go_context
from server.code.app.search.go_evidence import select_go
from server.code.app.search.go_generic_result import generic_result
from server.code.app.search.go_method_path import select_go_path
from server.code.app.search.go_observations import select_go_observations
from server.code.app.search.go_result import select_go_result
from server.code.app.search.go_result_fields import result_writer
from server.code.app.search.java_arguments import select_java_arguments
from server.code.app.search.java_companions import select_java_companions
from server.code.app.search.java_context import select_java_context
from server.code.app.search.java_documentation import select_documentation
from server.code.app.search.java_members import select_java_members
from server.code.app.search.java_overloads import select_static_overload
from server.code.app.search.java_validation import select_java_validation
from server.code.app.search.java_wrapper import select_java_wrapper, wrapper_request
from server.code.app.search.priors import query_names_file
from server.code.app.search.private_result import private_result
from server.code.app.search.python_branches import select_python_branch
from server.code.app.search.python_local_helpers import select_local_helpers
from server.code.app.search.python_operations import select_operations
from server.code.app.search.receiver_methods import select_receiver
from server.code.app.search.rust_conversion import include_parsed_value
from server.code.app.search.rust_evidence import select_rust
from server.code.app.search.rust_iteration_question import place_iterator
from server.code.app.search.script_evidence import select_script
from server.code.app.search.script_factories import select_factory
from server.code.app.search.script_projections import select_projection
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.units import CodeUnit


def _eligible(
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    *,
    fixed: int | None = None,
    outline_parts: tuple[str, ...] = (),
    named_outline: bool = False,
) -> bool:
    from server.code.app.search_fanout import FANOUT_MEMBER

    result = st.result
    if (
        not 1 < len(ranked) <= 3 * _POOL
        or (ranked[0].via != "both" and not named_outline)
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
    # A caller can reserve a longer prefix, for example when a type and its
    # constructor both resolved. Never move a resolved or ambiguous name.
    rows = st.definition_rows
    if not rows:
        return True
    ids = {str(row.get("chunk_id")) for row in rows}
    return (
        len(ids) == len(rows) == st.work.get("named_definitions")
        and (fixed is not None or len(ids) == 1)
        and all(len(row.get("symbol_ids") or ()) == 1 for row in rows)
        and ids.difference(outline_parts).issubset(u.unit_id for u in ranked[: fixed or 2])
    )


def _order(
    ranked: list[CodeUnit],
    selected: tuple[int, ...],
    query: str,
    fixed: int,
    *,
    bound: str = "",
    reserved: tuple[int, ...] = (),
) -> list[int]:
    # A cycle between a decorator and its callback cannot occupy two slots.
    if len(set(selected)) != len(selected):
        return []
    # A directly ranked function can have namesakes in its tests. Leave
    # every mentioned hit in place and fill the free slots around them.
    # A type alone cannot settle which competing method the caller means.
    mentioned = set(re.findall(r"\b\w+\b(?!\.\w)", query))
    if ranked[0].path.endswith(".java"):
        # In a qualified call the type before the dot can have its own slot.
        mentioned.update(re.findall(r"\b\w+\b(?=\s*\.)", query))
    named = {
        i
        for i, unit in enumerate(ranked[:_POOL_KEEP])
        if bare_name(unnumbered(unit.symbol)) in mentioned
    }
    if bound:
        # The factory identifies one override. Another implementation of
        # that method on an unnamed type is not the requested declaration.
        named.difference_update(
            i
            for i, u in enumerate(ranked[:_POOL_KEEP])
            if i not in selected
            and u.path.endswith(".java")
            and u.kind == "function"
            and unnumbered(u.symbol).endswith("." + bound)
            and not mentioned.intersection(unnumbered(u.symbol).rpartition("::")[2].split(".")[:-1])
        )
    pinned = set(range(fixed))
    pinned.update(reserved)
    if ranked[0].kind == "function" or ranked[0].path.endswith((".java", ".rs")):
        pinned.update(named.difference(selected))
    moved = [i for i in selected if i not in pinned]
    free = iter(moved + [i for i in range(len(ranked)) if i not in pinned and i not in selected])
    order = [i if i in pinned else next(free) for i in range(len(ranked))]
    if not set(selected).issubset(order[:_FIRST_PAGE]):
        return []
    # A two-result page must protect the caller just as a full page does.
    # Keep the decision independent of how deep a cursor retry searches.
    if any(previous in named and position > previous for position, previous in enumerate(order)):
        return []
    return order


def place_support(
    ranked: list[CodeUnit], helpers: list[CodeUnit], query: str, *, fixed: int
) -> list[CodeUnit]:
    """Keep named slots fixed when a graph read adds definitions to a group."""
    order = _insert(ranked, fixed - 1, helpers)
    if order is ranked:
        return ranked
    known = {u.unit_id for u in ranked}
    end = fixed + len(helpers)
    pool = [*ranked, *(u for u in order[fixed:end] if u.unit_id not in known)]
    position = {u.unit_id: i for i, u in enumerate(pool)}
    selected = tuple(position[u.unit_id] for u in helpers)
    slots = _order(pool, selected, query, fixed=fixed)
    if tuple(slots[fixed:end]) != selected:
        return ranked
    # Added definitions have no retrieval rank and inherit their slot's score.
    return [
        pool[j].model_copy(update={"score": ranked[min(i, len(ranked) - 1)].score})
        if j != i
        else pool[j]
        for i, j in enumerate(slots)
    ]


def _one_definition(unit: CodeUnit, duplicates: list[CodeUnit], *, python_parts: bool) -> bool:
    # A large method or factory can span several search chunks. One run of
    # continuation lines is not a second definition with the same name.
    parts = [unit, *(u for u in duplicates if u.path == unit.path and u.symbol == unit.symbol)]
    if len(parts) == 1:
        return True
    suffixes = (*_SCRIPT, ".py") if python_parts else _SCRIPT
    if len(parts) > 4 or not unit.path.endswith(suffixes):
        return False
    parts.sort(key=lambda u: u.start_line)
    prefixes = continuation_prefixes()
    return (
        not parts[0].body.startswith(prefixes)
        and len({u.unit_id for u in parts if u.unit_id}) == len(parts)
        and all(u.kind == "function" and 0 < u.start_line <= u.end_line for u in parts)
        and all(
            prev.end_line + 1 == u.start_line and u.body.startswith(prefixes)
            for prev, u in zip(parts, parts[1:], strict=False)
        )
    )


def _select(ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]) -> tuple[int, ...]:
    root = ranked[0]
    if root.path.endswith(".go"):
        return select_go(ranked, query, duplicates)
    if root.path.endswith(_SCRIPT):
        return select_script(ranked, query)
    return select_receiver(ranked, query, duplicates)


def place_python_operations(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    """Keep the methods of an operation together before same-file scores decay."""
    if not ranked or not ranked[0].path.endswith(".py"):
        return ranked
    query = " ".join(query.split())
    if not _eligible(st, ranked, query, fixed=_FIRST_PAGE):
        return ranked
    selected = select_operations(ranked, query, duplicates)
    priority: tuple[int, ...] = ()
    from server.code.app.search.function_question import group_subject

    if not selected and not st.definition_rows and "=" in query:
        from server.code.app.search.python_option_readers import select_readers

        budget = st.result.budget
        if budget is not None and not budget.left_ms():
            return ranked
        selected = select_readers(ranked, query, duplicates)
        if budget is not None and not budget.left_ms():
            return ranked
        priority = selected[:2]

    # "My reader r calls r.seek()" supplies an input to the question.
    subject = re.sub(
        r"^((?:My|Our) (?:\w+ ){1,3}([a-z_]\w*)) (?:calls|uses) (?=\2\.\w+\()",
        r"\1 runs ",
        query,
    )
    if not selected and "`" in query and len(st.definition_rows) == 1:
        from server.code.app.search.python_instances import select_instance

        budget = st.result.budget
        if budget is not None and not budget.left_ms():
            return ranked
        resolved = str(st.definition_rows[0]["chunk_id"])
        selected = select_instance(ranked, query, duplicates, resolved)
        if budget is not None and not budget.left_ms():
            return ranked
    if not selected:
        budget = st.result.budget
        if (
            "with " not in query
            or len(st.definition_rows) > 1
            or (budget is not None and not budget.left_ms())
        ):
            return ranked
        if st.definition_rows:
            from server.code.app.search.python_context_manager import select_context_manager

            resolved = str(st.definition_rows[0]["chunk_id"])
            if not (context := select_context_manager(ranked, query, duplicates, resolved)):
                return ranked
            selected, subject = context
        else:
            from server.code.app.search.python_with_block import select_with_block

            if not (block := select_with_block(ranked, query, duplicates)):
                return ranked
            selected, priority, subject = block
        if budget is not None and not budget.left_ms():
            return ranked
    if not group_subject(subject, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)):
        return ranked
    ids = {str(r["chunk_id"]) for r in st.definition_rows}
    named = set(re.findall(r"\b\w+\b", query))
    reserved = tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.unit_id in ids or (i not in selected and bare_name(unnumbered(u.symbol)) in named)
    )
    placed = _place(st, ranked, subject, duplicates, selected, priority=priority, reserved=reserved)
    if placed is not ranked and subject != query:
        st.group_question = subject
    return placed


def _place_path(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    if not _eligible(st, ranked, query, fixed=3):
        return ranked
    if context := select_go_context(ranked, query, duplicates):
        selected, subject = context
        order = _place(st, ranked, query, duplicates, selected, fixed=3, priority=selected[:2])
        if order is not ranked:
            st.group_question = subject
        return order
    if _eligible(st, ranked, query, fixed=2) and (
        observations := select_go_observations(ranked, query, duplicates)
    ):
        selected, placement, subject = observations
        reserved = tuple(i for i in selected if i < _FIRST_PAGE)
        order = _place(st, ranked, placement, duplicates, selected, fixed=2, reserved=reserved)
        if order is not ranked:
            st.group_question = subject
        return order
    if not (path := select_go_path(ranked, query, duplicates)) or not _eligible(
        st, ranked, query, fixed=path.fixed
    ):
        return ranked
    direct = select_go(ranked, query, duplicates) if _eligible(st, ranked, query) else ()
    if direct:
        # Leave a complete path or a possible callback to the direct selector.
        # A method in another file can follow its guards when a slot remains.
        root, helper = path.selected
        if direct[0] != root or helper in direct or ")(" in ranked[root].body:
            return ranked
        order = _place(st, ranked, query, duplicates, (*direct, helper), priority=direct)
    else:
        order = _place(st, ranked, path.query, duplicates, path.selected, fixed=path.fixed)
    if order is not ranked:
        st.group_question = path.subject
    return order


def _outline_declaration(root: CodeUnit, duplicates: list[CodeUnit]) -> tuple[str, ...]:
    """A continuation can stand for a pinned declaration only across an unbroken range."""
    prefixes = continuation_prefixes()
    if (
        root.kind != "class_skeleton"
        or not root.body.startswith(prefixes)
        or len(duplicates) > 3 * _POOL
    ):
        return ()
    pieces = [
        u
        for u in duplicates
        if u.path == root.path
        and u.symbol == root.symbol
        and u.kind == "class_skeleton"
        and u.start_line < root.start_line
    ]
    if len({u.start_line for u in pieces}) != len(pieces):
        return ()
    start = root.start_line
    for u in sorted(pieces, key=lambda u: u.start_line, reverse=True):
        if (
            not u.unit_id
            or u.namespace
            or not 0 < u.start_line <= u.end_line
            or u.end_line + 1 != start
        ):
            return ()
        if not u.body.startswith(prefixes):
            return (u.unit_id,)
        start = u.start_line
    return ()


def place_java_context(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    """Keep the best outline and every resolved position when choosing method bodies."""
    if not ranked or not ranked[0].path.endswith(".java"):
        return ranked
    query = " ".join(query.split())
    parts = _outline_declaration(ranked[0], duplicates)
    ids = {str(r.get("chunk_id")) for r in st.definition_rows}
    resolved = ranked[0].unit_id in ids and ranked[0].kind == "class_skeleton"
    if not _eligible(
        st,
        ranked,
        query,
        fixed=_FIRST_PAGE,
        outline_parts=parts,
        named_outline=resolved and ranked[0].via == "lexical",
    ):
        return ranked
    reserved = tuple(i for i, u in enumerate(ranked[:_FIRST_PAGE]) if u.unit_id in ids)
    if resolved and (arguments := select_java_arguments(ranked, query, duplicates)):
        trial, members = arguments
        # Keep every alternative in its original slot, including the helper's overload.
        symbols = {trial[i].symbol for i in members}
        keep = reserved + tuple(
            i for i, u in enumerate(ranked[:_POOL_KEEP]) if i not in members and u.symbol in symbols
        )
        order = _place(st, trial, query, [], members, reserved=keep)
        if order is not trial:
            st.group_question = query
            return order
    if ranked[0].via != "both":
        return ranked
    if not st.definition_rows and ranked[0].kind == "other":
        checks = select_java_validation(ranked, query, duplicates, st.java_methods)
        if checks:
            return _place(st, ranked, query, duplicates, checks)
    if companions := select_static_overload(
        ranked, query, duplicates, reserved
    ) or select_java_companions(ranked, query, duplicates, reserved):
        trial, members = companions
        order = _place(st, trial, query, [], members, reserved=reserved)
        if order is not trial:
            st.group_question = query
            return order
    if not (selected := select_java_context(ranked, query, duplicates)):
        documented, request = select_documentation(
            ranked, query, duplicates, reserved, st.java_methods
        )
        if not documented:
            return ranked
        if len(documented) == 1 or all(ranked[i].kind == "other" for i in documented):
            # Keep file decay and cursor order. Serving checks that every part
            # of a split comment still appears on the requested page.
            group = tuple(ranked[i].unit_id for i in sorted(documented))
            if (
                (st.result.budget is None or st.result.budget.left_ms())
                and all(group)
                and len({u.unit_id for u in ranked}) == len(ranked)
            ):
                st.body_group = group
                if len(group) > 1:
                    st.group_question = request
            return ranked
        # Evidence already on the page needs a body, not a new position.
        keep = reserved + tuple(i for i in documented if i < _FIRST_PAGE)
        order = _place(st, ranked, query, [], documented, reserved=keep)
        if order is not ranked:
            st.group_question = request
        return order
    # This selector checked every competing chunk, including overloads
    # that cannot accept the literal supplied by the caller.
    return _place(st, ranked, query, [], selected, reserved=reserved)


def _named_slots(ranked: list[CodeUnit], query: str, selected: tuple[int, ...]) -> tuple[int, ...]:
    # Keep other named hits in their original slots. A query can
    # also name events whose documentation ranks beside the class.
    words = set(re.findall(r"\b\w+\b", query))
    return tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if i not in selected and bare_name(unnumbered(u.symbol)) in words
    )


async def _place_installed(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    from server.code.api.models_search import SEARCH_MAX_RESULTS
    from server.code.app.search.python_bound_operations import _affordable
    from server.code.app.search.script_instances import installed_methods

    if (
        not st.definition_rows
        or "const " not in query
        or "new " not in query
        or not _eligible(
            st, ranked, query, outline_parts=_outline_declaration(ranked[0], duplicates)
        )
        or not (match := await installed_methods(st, ranked, duplicates, query))
    ):
        return ranked
    selected, subject, protected = match
    # A short page can already reach the worker or installer before the public wrapper.
    early = tuple(i for i in selected if i < _FIRST_PAGE)
    named = _named_slots(ranked, query, selected)
    reserved = protected + early + named
    direct = {i for i in protected + early if i < SEARCH_MAX_RESULTS}
    direct.update(i for i in named if i < SEARCH_MAX_RESULTS and ranked[i].kind == "function")
    preview = _order(ranked, selected, subject, 1, reserved=reserved)
    if not preview or (direct and not _affordable(ranked, preview, direct)):
        return ranked
    order = _place(
        st, ranked, subject, duplicates, selected, priority=selected[:2], reserved=reserved
    )
    if order is not ranked:
        st.group_question = subject
        # A longer page can afford the override even before its card moves up.
        direct.update(i for i in selected if i < SEARCH_MAX_RESULTS)
        st.direct_sources = ranked, frozenset(ranked[i].unit_id for i in direct)
    return order


async def _place_private(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    pair, subject = await private_result(st, ranked, query, duplicates)
    if not pair:
        return ranked
    reserved = _named_slots(ranked, query, pair)
    order = _place(st, ranked, subject, duplicates, pair, reserved=reserved)
    if order is not ranked:
        st.group_question = subject
    return order


def _place_example(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    from server.code.app.search.python_input_examples import select_input_example

    budget = st.result.budget
    if st.definition_rows or (budget is not None and not budget.left_ms()):
        return ranked
    example = select_input_example(ranked, query, duplicates)
    if not example or (budget is not None and not budget.left_ms()):
        return ranked
    # The input can itself contain paths and function names. Only the
    # surrounding prose tells us which results the caller wants to keep.
    subject, members = example
    if not _eligible(st, ranked, subject):
        return ranked
    pair = members[:2]
    order = _place(st, ranked, subject, duplicates, members, priority=pair)
    if order is ranked and members != pair:
        order = _place(st, ranked, subject, duplicates, pair)
    if order is not ranked:
        st.group_question = subject
    return order


def _place_local(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    if st.definition_rows:
        return ranked
    if not (local := select_local_helpers(ranked, query, duplicates)):
        return ranked
    subject, members = local
    order = _place(st, ranked, query, duplicates, members, entry=0)
    if order is not ranked:
        st.group_question = subject
    return order


async def _place_go(
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    *,
    allow_callback: bool,
) -> list[CodeUnit]:
    order = _place_path(st, ranked, query, duplicates)
    if order is not ranked:
        return order
    if (
        len(st.definition_rows) == 1
        and _eligible(st, ranked, query, fixed=_FIRST_PAGE)
        and (
            steps := select_go_result(
                ranked, query, duplicates, str(st.definition_rows[0]["chunk_id"])
            )
        )
    ):
        producer = next(
            i for i, u in enumerate(ranked) if u.unit_id == str(st.definition_rows[0]["chunk_id"])
        )
        if allow_callback and (
            writer := await result_writer(
                ranked, query, duplicates, ranked[producer], steps, st.result.budget
            )
        ):
            i, start, end, setup = writer
            # The verified header is part of the writer, not a second declaration.
            hidden = [u for u in duplicates if u.symbol != ranked[i].symbol]
            order = _place(
                st,
                ranked,
                query,
                hidden,
                (*steps, i),
                fixed=0,
                priority=steps,
                reserved=(producer,),
            )
            if order is not ranked:
                # A single sentence can name the producer alongside both observations.
                st.supporting_ids += (ranked[producer].unit_id,)
                st.result_windows = {
                    ranked[i].unit_id: (start, end),
                    ranked[producer].unit_id: (setup, ranked[producer].end_line),
                }
                return order
        return _place(st, ranked, query, duplicates, steps)
    if (
        allow_callback
        and "[]string" in query
        and _eligible(st, ranked, query, fixed=_FIRST_PAGE - 1)
        and (args := await select_go_arguments(ranked, query, duplicates, st.result.budget))
    ):
        selected, placement = args
        order = _place(st, ranked, placement, duplicates, selected, fixed=_FIRST_PAGE - 1)
        if order is not ranked:
            return order
    if (
        allow_callback
        and len(st.definition_rows) == 1
        and not st.result.path_prefix
        and not st.supporting_ids
        and not st.imported_id
        and not st.definition_rows[0].get("ambiguous_scope")
        and str(st.definition_rows[0].get("chunk_id")) == ranked[0].unit_id
        and _eligible(st, ranked, query)
        and (chain := await generic_result(ranked, query, duplicates, st.result.budget))
    ):
        order = _place(st, ranked, query, duplicates, chain)
        if order is not ranked:
            st.direct_sources = ranked, frozenset((ranked[0].unit_id,))
            return order
    return ranked


def _place_rust(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    if ".unwrap()" in query:
        placed = place_iterator(st, ranked, query, duplicates)
        if placed is not ranked:
            return placed
    if not (rust := select_rust(ranked, query, duplicates)):
        return ranked
    placed = _place(st, rust.ranked, rust.query or query, rust.duplicates, rust.selected)
    if placed is rust.ranked:
        return ranked
    if rust.query:
        st.group_question = rust.query
    return include_parsed_value(st, placed, rust.duplicates, query)


async def _place_script(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> list[CodeUnit]:
    order = await _place_private(st, ranked, query, duplicates)
    if order is not ranked:
        return order
    selected = await select_factory(st, ranked, query, duplicates)
    if not selected and (projection := await select_projection(st, ranked, query, duplicates)):
        # A qualifier or argument can be a named hit in its own right.
        # Moving a larger card ahead of it can also push it off a short page.
        mentioned = set(re.findall(r"[\w$]+", query))
        direct = tuple(
            i
            for i, u in enumerate(ranked[:_POOL_KEEP])
            if bare_name(unnumbered(u.symbol)) in mentioned
        )
        # A deeper page may still spend its entire budget on those
        # preceding cards. Keep every unselected direct hit in the prefix.
        last = max(
            (i for i in direct if i < _FIRST_PAGE or i not in projection.selected), default=0
        )
        if last >= _FIRST_PAGE:
            return ranked
        placed = _place(
            st,
            ranked,
            query,
            duplicates,
            projection.selected,
            priority=projection.selected[:3],
            request=projection.request,
            fixed=last + 1,
        )
        if placed is not ranked:
            st.result_windows = projection.windows
            st.option_table_id = ranked[projection.selected[-1]].unit_id
            st.group_question = projection.request
            st.direct_sources = ranked, frozenset(ranked[i].unit_id for i in direct)
        return placed
    return _place(st, ranked, query, duplicates, selected) if selected else ranked


async def place_related(
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    *,
    allow_callback: bool = True,
    verify_factory: VerifyFactory | None = None,
) -> list[CodeUnit]:
    """Use existing hits only. Each slot keeps its score and each hit keeps its retrieval ranks."""
    if not ranked or not ranked[0].path.endswith((".go", ".py", ".java", ".rs", *_SCRIPT)):
        return ranked
    query = " ".join(query.split())
    if ranked[0].path.endswith(_SCRIPT):
        order = await _place_installed(st, ranked, query, duplicates)
        if order is not ranked:
            return order
    if ranked[0].path.endswith(".go"):
        order = await _place_go(st, ranked, query, duplicates, allow_callback=allow_callback)
        if order is not ranked:
            return order
    if allow_callback and ranked[0].path.endswith(".py") and ("```" in query or "~~~" in query):
        order = _place_example(st, ranked, query, duplicates)
        if order is not ranked:
            return order
    # Some selectors reserve enough leading slots for two resolved
    # definitions, such as an outline and its constructor.
    java = ranked[0].path.endswith(".java")
    python_pair = ranked[0].path.endswith(".py") and len(st.definition_rows) == 2
    if not _eligible(st, ranked, query, fixed=3 if java or python_pair else None):
        return ranked
    # Resolve the shared question parser here because it imports search.
    from server.code.app.search.function_question import _OTHER_SUBJECT

    if _OTHER_SUBJECT.search(query):
        return ranked
    if java:
        selected = select_java_members(ranked, query, duplicates)
        if selected:
            return _place(st, ranked, query, duplicates, selected, fixed=3)
        if wrapper := select_java_wrapper(ranked, query, duplicates, st.java_methods):
            return _place(
                st,
                ranked,
                query,
                duplicates,
                wrapper,
                fixed=3,
                bound=bare_name(ranked[wrapper[1]].symbol),
            )
        return ranked
    if ranked[0].path.endswith(".rs"):
        return _place_rust(st, ranked, query, duplicates)
    if ranked[0].path.endswith(".py") and st.definition_rows:
        defined = {str(row["chunk_id"]) for row in st.definition_rows}
        if branch := select_python_branch(ranked, query, duplicates, defined):
            return _place(
                st,
                ranked,
                query,
                duplicates,
                branch.members,
                fixed=branch.fixed,
                entry=branch.entry,
            )
        # Other selectors only protect one resolved definition.
        if python_pair:
            return ranked
    if ranked[0].path.endswith(".py") and (hook := select_emitted_hook(ranked, query, duplicates)):
        generator, documentation = hook
        return _place(st, ranked, query, duplicates, (generator,), entry=documentation)
    if "@" not in query and (failure := select_failure(ranked, query, duplicates)):
        # A package can also export a function with the package name.
        # "What does pkg use?" refers to the qualifier of pkg.api here.
        query = re.sub(
            rf"\b(?i:does|did|will|would|can)\s+{re.escape(failure.owner)}(?=\s+\w+)",
            "it",
            query,
        )
        return _place(st, ranked, query, duplicates, failure.helpers, entry=failure.entry)
    selected = _select(ranked, query, duplicates)
    if not selected and allow_callback and ranked[0].path.endswith(_SCRIPT):
        return await _place_script(st, ranked, query, duplicates)
    if not selected and "@" in query and ranked[0].path.endswith(".py"):
        selected = await select_decorator(ranked, query, duplicates, verify_factory)
        # Split helpers or pinned results can leave room for only the decorator.
        if len(selected) > 1:
            order = _place(st, ranked, query, duplicates, selected)
            if order is not ranked:
                return order
            selected = selected[:1]
    if not selected:
        return (
            _place_local(st, ranked, query, duplicates)
            if ranked[0].path.endswith(".py")
            else ranked
        )
    if allow_callback and ranked[0].path.endswith(".go"):
        extended = await extend_callback(ranked, selected, duplicates, st.result.budget)
        if extended != selected:
            order = _place(st, ranked, query, duplicates, extended, priority=selected)
            if order is not ranked:
                return order
    # Extra evidence must not displace a direct call when other names are pinned.
    return _place(st, ranked, query, duplicates, selected)


def _place(
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    selected: tuple[int, ...],
    *,
    priority: tuple[int, ...] = (),
    entry: int | None = None,
    fixed: int = 1,
    bound: str = "",
    reserved: tuple[int, ...] = (),
    request: str = "",
) -> list[CodeUnit]:
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search.function_question import asks_for_wrapper

    subject = wrapper_request(query) if bound else request or query
    for i in selected:
        name = bare_name(ranked[i].symbol)
        if asks_for_named_callers(subject, name) or asks_for_wrapper(subject, name):
            return ranked
    if (
        not all(
            _one_definition(ranked[i], duplicates, python_parts=entry is not None) for i in selected
        )
        or len({u.unit_id for u in ranked}) != len(ranked)
        or any(not ranked[i].unit_id for i in selected)
    ):
        return ranked
    if (
        fixed == 1
        and st.definition_rows
        and str(st.definition_rows[0]["chunk_id"]) == ranked[1].unit_id
    ):
        fixed = 2
    # Reserve the public card before larger helpers can exhaust a small page.
    placement = selected if entry is None or entry in selected else (entry, *selected)
    order = _order(ranked, placement, query, fixed, bound=bound, reserved=reserved)
    if not order:
        return ranked
    # A short page can fit the direct pair even when the supporting bodies are too large.
    group = priority or selected
    if bound:
        st.group_question = subject
    st.body_group = tuple(ranked[i].unit_id for i in order[:_FIRST_PAGE] if i in group)
    st.supporting_ids = tuple(ranked[i].unit_id for i in placement if i not in group)
    st.result.score_explanation_extra = f"related_methods={len(selected)}"
    return [
        ranked[j].model_copy(update={"score": ranked[i].score})
        if ranked[i].score != ranked[j].score
        else ranked[j]
        for i, j in enumerate(order)
    ]
