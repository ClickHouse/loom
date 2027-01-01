"""Compare the Go implementations that two wrappers register on one receiver."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.app.search import called_helpers, script_bindings
from server.code.app.search import connectivity as graph
from server.code.app.search.go_callbacks import _body, _field, _one, _parts, _returned, _text
from server.code.app.search.go_evidence import _QUOTED, _declaration, go_source, package_selector
from server.code.app.search.go_method_path import _members, receiver_body
from server.code.app.search.go_observations import _SELECTOR
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.related_methods import _eligible, place_support
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.go_implementors import compatible
from server.code.domain.extract.go_receivers import GoReceiverTyper, go_receiver_chain
from server.code.domain.extract.lang_go import go_build_constraint, parse_go
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.treesitter import ParsedFile, Symbol
from server.code.domain.index.overlay_merge import build_constrained
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo


class _Registration(NamedTuple):
    wrapper: CodeUnit
    method: str
    factory: str


class _Comparison(NamedTuple):
    seeds: list[CodeUnit]
    choices: list[_Registration]
    action: CodeUnit
    placement: str


def _registration(unit: CodeUnit) -> _Registration | None:
    if not (decl := _declaration(unit)) or not (method := receiver_body(decl)):
        return None
    receiver, source = method
    # Only one statement. The first argument must be a package function,
    # not a parameter, a method on another object or a saved callback.
    call = re.fullmatch(rf"{receiver}\.(\w+)\((\w+)\([\w,&* ]*\)(?:,[\w,. ]*)?\) }}", source)
    if not call or len(re.findall(rf"\b{call[2]}\b", decl[1])) != 1:
        return None
    return _Registration(unit, call[1], call[2])


def _choice(unit: CodeUnit, units: dict[str, CodeUnit]) -> _Registration | None:
    if direct := _registration(unit):
        return direct
    if not (decl := _declaration(unit)) or not (method := receiver_body(decl)):
        return None
    receiver, source = method
    # A convenience method may allocate the destination, pass it to
    # another wrapper and return its address.
    call = re.fullmatch(
        rf"(?:(\w+) := [\w*\[\]]+{{}} )?{receiver}\.(\w+)\(([\w,&. ]*)\)(?(1) return &?\1) }}",
        source,
    )
    if not call or (call[1] and not re.search(rf"(?:^|, )&?{call[1]}(?:,|$)", call[3])):
        return None
    if not (wrapper := units.get(f"{unit.symbol.rpartition('::')[0]}::{call[2]}")):
        return None
    return _registration(wrapper) if wrapper.path == unit.path else None


def _comparison(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> _Comparison | None:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    first, anchor = ranked[:2]
    owner = first.symbol.rpartition("::")[0]
    package, typ = package_selector(anchor)
    if (
        owner != anchor.symbol
        or not typ.isidentifier()
        or not go_source(first.path)
        or not (lead := _registration(first))
    ):
        return None
    prose = _QUOTED.sub(" ", query)
    refs = _SELECTOR.findall(prose)
    calls = [(obj, name) for obj, name in refs if obj != package]
    if len(calls) != 3 or refs.count((package, typ)) != 1 or len(refs) != 4:
        return None
    obj, operation = calls[-1]
    names = [name for _, name in calls]
    type_name = rf"{re.escape(package)}\.{typ}"
    # Two selectors name alternatives. Only the operation is invoked.
    # A test can describe a run of both alternatives.
    request = re.sub(r"\b(?:in|for|after) (?:each|either|both) tests?\b", "", prose, flags=re.I)
    if (
        len(set(names)) != 3
        or any(receiver != obj for receiver, _ in calls)
        or not re.search(rf"\b{obj}\.{operation}\(", prose)
        or called_names(prose) != {operation}
        or not re.search(
            rf"\b{type_name} (?:named|called) {obj}\b|"
            rf"\b(?:var )?{obj} (?:is (?:an? )?)?\*?{type_name}\b",
            prose,
        )
        or re.search(rf"\b{obj}\s*:?=|\b(?:instead|without|except|rather|not)\b", prose, re.I)
        or not asks_for_behavior_source(request)
        or not group_subject(prose, [], ())
    ):
        return None
    units = _members(first, ranked, duplicates)
    targets = [f"{owner}::{name}" for name in names]
    if any(
        package_selector(u) == (package, typ) and u.symbol != owner and go_source(u.path)
        for u in (*ranked, *duplicates)
    ) or any(s not in units for s in [first.symbol, owner, *targets]):
        return None
    left, right, action = (units[s] for s in targets)
    choices = [c for u in (left, right) if (c := _choice(u, units))]
    if (
        len(choices) != 2
        or {c.method for c in choices} != {lead.method}
        or len({c.factory for c in choices}) != 2
        or not any(c.wrapper.path == first.path and c.factory == lead.factory for c in choices)
        or action.path != anchor.path
        or not _declaration(action)
    ):
        return None
    choices_and_seeds = [first, anchor, left, right, action, *(c.wrapper for c in choices)]
    seeds = list({u.symbol: u for u in choices_and_seeds}.values())
    # Only the bound methods can yield their slots to the concrete methods.
    placement = re.sub(rf"(?<![\w.]){obj}\.(?:{'|'.join(names)})\b", "it", prose)
    return _Comparison(seeds, choices, action, placement)


def _method_node(pf: ParsedFile, line: int) -> Any:
    return next(
        (
            n
            for n in pf.tree.root_node.named_children
            if n.type == "method_declaration" and n.start_point[0] + 1 == line
        ),
        None,
    )


def _receiver_field(receiver: str, operand: str) -> str:
    """Keep each selector and index so sibling destinations stay distinct."""
    if receiver in {"", "_"} or not operand.startswith(receiver + "."):
        return ""
    return operand[len(receiver) + 1 :]


def _stored_field(pf: ParsedFile, node: Any, steps: list[Any], index: int, operand: str) -> str:
    receiver = _text(_one(node, "receiver"), "name")
    if field := _receiver_field(receiver, operand):
        return field
    local = re.split(r"[.\[]", operand, maxsplit=1)[0]
    for i, step in enumerate(steps[:index]):
        if (
            step.type == "short_var_declaration"
            and _text(step, "left").partition(",")[0] == local
            and (value := _one(step, "right"))
            and value.type in {"index_expression", "selector_expression"}
        ):
            # A second assignment can switch the selected entry before the call.
            if any(re.search(rf"\b{re.escape(local)}\b", _text(s)) for s in steps[i + 1 : index]):
                return ""
            path = go_receiver_chain(value, pf.source)
            return _receiver_field(receiver, path + operand[len(local) :]) if path else ""
    return ""


def _registration_fields(pf: ParsedFile, node: Any) -> set[str]:
    receiver = _text(_one(node, "receiver"), "name")
    return {
        field
        for step in named_descendants(node, stop_at="func_literal")
        if step.type == "assignment_statement"
        for target in _parts(step, "left")
        if (field := _receiver_field(receiver, go_receiver_chain(target, pf.source)))
    }


def _direct_call(step: Any) -> Any:
    if step.type == "expression_statement":
        return _one(step)
    if step.type == "short_var_declaration":
        return _one(step, "right")
    return _returned(step)


def _dispatch(parsed: dict[str, ParsedFile], action: CodeUnit, registration: Symbol) -> str:
    # Resolve the receiver at the call site. Two interfaces can both
    # declare this method, even in the same package.
    param = re.match(r"\(\w+ (\w+)[,)]", registration.signature)
    if not param or registration.kind != "function":
        return ""
    pf = parsed[action.path]
    node = _method_node(pf, action.start_line)
    steps = _body(node)
    method = bare_name(action.symbol)
    calls = [
        (i, call)
        for i, step in enumerate(steps)
        if (call := _direct_call(step))
        and call.type == "call_expression"
        and _text(_field(call, "function"), "field") == method
    ]
    if len(calls) != 1:
        return ""
    index, call = calls[0]
    operand = go_receiver_chain(_field(_field(call, "function"), "operand"), pf.source)
    register = parsed[registration.path]
    writer = _method_node(register, registration.start_line)
    if not writer or not operand or not (field := _stored_field(pf, node, steps, index, operand)):
        return ""
    # Assigning an entry supplies its members, but not a sibling selector.
    written = _registration_fields(register, writer)
    if written and not any(
        field == name or field.startswith((name + ".", name + "[]")) for name in written
    ):
        return ""
    resolved = GoReceiverTyper(pf).type_of(call.start_point[0] + 1, operand)
    return resolved if resolved == param[1] else ""


def _input_type(signature: str) -> str:
    # The general compatibility check compares arity and results. This
    # particular call forwards a single value whose type must match too.
    match = re.match(r"\((?:\w+ )?([\w*\[\].]+)\)", signature)
    return match[1] if match else ""


def _input_helper(node: Any) -> str:
    """Only a direct conversion of the method's input can use the last slot."""
    param = _text(_one(node, "parameters"), "name")
    steps = _body(node)
    if not steps or not param:
        return ""
    if steps[0].type not in {"short_var_declaration", "return_statement"}:
        return ""
    call = _direct_call(steps[0])
    if not call or call.type != "call_expression" or _text(_one(call, "arguments")) != param:
        return ""
    target = _text(call, "function")
    receiver = _text(_one(node, "receiver"), "name")
    return target if target.isidentifier() and target not in {param, receiver} else ""


def _steps(sources: dict[str, bytes], pair: _Comparison) -> list[Symbol]:
    if any(
        build_constrained(path, ()) or go_build_constraint(data) for path, data in sources.items()
    ):
        return []
    parsed = {path: parse_go(path, data) for path, data in sources.items()}
    if any(pf.tree is None or pf.tree.root_node.has_error for pf in parsed.values()):
        return []
    symbols = [s for pf in parsed.values() for s in pf.symbols]
    count = Counter(s.qualified_name for s in symbols)
    unique = {s.qualified_name: s for s in symbols if count[s.qualified_name] == 1}
    if any(u.symbol not in unique or unique[u.symbol].path != u.path for u in pair.seeds):
        return []
    owner, _, action = pair.action.symbol.rpartition("::")
    package = owner.partition("::")[0]
    register = unique.get(f"{owner}::{pair.choices[0].method}")
    if not register or not (interface := _dispatch(parsed, pair.action, register)):
        return []
    required = unique.get(f"{package}::{interface}::{action}")
    if not required or required.kind != "method" or not (arg := _input_type(required.signature)):
        return []
    methods: list[Symbol] = []
    helpers: list[Symbol] = []
    for choice in pair.choices:
        ctor = unique.get(f"{package}::{choice.factory}")
        if (
            not ctor
            or ctor.kind != "function"
            or ctor.path != choice.wrapper.path
            or not ctor.return_type.isidentifier()
            or not ctor.signature.endswith(" *" + ctor.return_type)
        ):
            return []
        name = f"{package}::{ctor.return_type}::{action}"
        implementation = unique.get(name)
        if (
            not implementation
            or implementation.kind != "function"
            or implementation.path != ctor.path
            or _input_type(implementation.signature) != arg
            or not compatible(required.signature, implementation.signature)
        ):
            return []
        methods.append(implementation)
        node = _method_node(parsed[ctor.path], implementation.start_line)
        target = unique.get(f"{package}::{_input_helper(node)}")
        if target and target.kind == "function" and target.path == ctor.path:
            helpers.append(target)
    if methods[0].id == methods[1].id:
        return []
    return methods + (helpers if len(helpers) == 1 else [])


async def place_go_registrations(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    """Keep the leading registration and its type ahead of concrete behavior."""
    query = " ".join(query.split())
    if (
        len(ranked) <= _FIRST_PAGE
        or ranked[1].kind != "class_skeleton"
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or "called_helpers_ms" in st.work
        or any(u.namespace for u in duplicates)
        or not _eligible(st, ranked, query, fixed=2)
        or not (pair := _comparison(ranked, query, duplicates))
        or any(len(st.ranked_symbols.get(u.unit_id, [])) != 1 for u in pair.seeds)
    ):
        return ranked

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        paths = sorted({u.path for u in pair.seeds})
        allow = graph._eligible(org, ns, "", "")
        if not all(map(allow, paths)):
            return ranked, frozenset()
        files = await repo.file_rows_for_paths(org, ns, paths)
        sources = await script_bindings.verified_sources(
            org, ns, pin["git_head"]["value"], files, paths
        )
        if not script_bindings.matching_text(sources, pair.seeds):
            raise graph._Gap("stale seed")
        selected = await asyncio.to_thread(_steps, sources, pair)
        if not selected:
            return ranked, frozenset()
        paths_by_name = {s.qualified_name: s.path for s in selected}
        if any(unnumbered(u.symbol) in paths_by_name for u in duplicates) or any(
            unnumbered(u.symbol) in paths_by_name and paths_by_name.get(u.symbol) != u.path
            for u in ranked
        ):
            return ranked, frozenset()
        root = ranked[0]
        seeds = {st.ranked_symbols[u.unit_id][0]: u for u in pair.seeds}
        ids = [st.ranked_symbols[root.unit_id][0], *(s.id for s in selected)]
        nodes = await graph._definitions(repo, org, ns, [*seeds, *ids[1:]], allow)
        if (
            len(nodes) != len(pair.seeds) + len(selected)
            or any(not graph._owns(nodes[sid], u, first=True) for sid, u in seeds.items())
            or any(
                nodes[s.id]["path"] != s.path or nodes[s.id]["qualified_name"] != s.qualified_name
                for s in selected
            )
        ):
            return ranked, frozenset()
        checked = await graph._verify_files(repo, org, ns, nodes)
        if any(file["blob_sha"] != files[path]["blob_sha"] for path, file in checked.items()):
            raise graph._Gap("stale definition")
        units = await called_helpers.definition_units(repo, org, ns, st.model, root, ids, nodes)
        if not units or not script_bindings.matching_text(sources, units):
            return ranked, frozenset()
        order = place_support(ranked, units, pair.placement, fixed=2)
        if order is ranked:
            return ranked, frozenset()
        known = {u.unit_id for u in ranked}
        await graph.annotate_added(
            repo,
            org,
            ns,
            {
                sid: u
                for sid, u in zip(ids[1:], order[2 : 2 + len(selected)], strict=True)
                if u.unit_id not in known
            },
        )
        return order, frozenset(u.unit_id for u in units)

    try:
        order, added = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return ranked
    if added:
        st.body_group = tuple(u.unit_id for u in order[2 : 2 + len(added)])
        st.group_question = pair.placement
        st.work["called_helpers"] = len(added)
        st.result.score_explanation_extra = f"called_helpers={len(added)}"
    return order
