"""Compare the Go implementations that two wrappers register on one receiver."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Iterator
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
from server.code.domain.extract import bounded_parse, lang_go
from server.code.domain.extract.go_implementors import compatible
from server.code.domain.extract.go_receivers import GoReceiverTyper, go_receiver_chain
from server.code.domain.extract.lang_go import go_build_constraint, parse_go
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.treesitter import ParsedFile, Symbol
from server.code.domain.index.overlay_merge import build_constrained
from server.code.domain.index.state import IndexState
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.core.background import read_beside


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


def _writes(node: Any) -> Iterator[tuple[Any, Any]]:
    for stmt in named_descendants(node, stop_at="func_literal"):
        if stmt.type in {"var_spec", "const_spec"}:
            targets = stmt.children_by_field_name("name")
        elif stmt.type in {"short_var_declaration", "assignment_statement", "range_clause"}:
            targets = _parts(stmt, "left")
        else:
            continue
        for target in targets:
            yield stmt, target


def _destination(pf: ParsedFile, target: Any) -> str:
    # Assigning through *r also replaces the receiver.
    while target and target.type in {"parenthesized_expression", "unary_expression"}:
        target = _one(target)
    return go_receiver_chain(target, pf.source) if target else ""


def _parameter_read(
    pf: ParsedFile, expr: Any, params: set[str], writes: list[tuple[Any, str]]
) -> bool:
    if not expr:
        return False
    key = go_receiver_chain(expr, pf.source)
    if "[]" in key or key.partition(".")[0] not in params:
        return False
    # A write to item or item.key changes item.key.name. A write after
    # normalization cannot change the local that captured the original key.
    return not any(
        path and stmt.start_byte < expr.start_byte and (path == key or key.startswith(path + "."))
        for stmt, path in writes
    )


def _parameter_key(pf: ParsedFile, node: Any, index: Any) -> bool:
    # The typer erases indices. Require a caller-supplied key, possibly
    # normalized by one direct receiver method, not a fixed map entry.
    params = {
        _text(c) for p in _parts(node, "parameters") for c in p.children_by_field_name("name")
    }
    if not index:
        return False
    writes = [
        (stmt, _destination(pf, t))
        for stmt, t in _writes(node)
        if stmt.start_byte < index.start_byte
    ]
    if _parameter_read(pf, index, params, writes):
        return True
    if index.type != "identifier" or _text(index) in params:
        return False
    assigned = [stmt for stmt, path in writes if path == _text(index)]
    if (
        len(assigned) != 1
        or assigned[0].type != "short_var_declaration"
        or assigned[0] not in _body(node)
    ):
        return False
    call = _one(assigned[0], "right")
    receiver = _text(_one(node, "receiver"), "name")
    if (
        not call
        or call.type != "call_expression"
        or _text(_field(call, "function"), "operand") != receiver
    ):
        return False
    return _parameter_read(pf, _one(call, "arguments"), params, writes)


def _dynamic_indices(pf: ParsedFile, node: Any, operand: Any) -> bool:
    while operand and operand.type in {"selector_expression", "index_expression"}:
        if operand.type == "index_expression" and not _parameter_key(
            pf, node, _field(operand, "index")
        ):
            return False
        operand = _field(operand, "operand")
    return True


def _stored_field(pf: ParsedFile, node: Any, steps: list[Any], index: int, operand: str) -> str:
    receiver = _text(_one(node, "receiver"), "name")
    for stmt, target in _writes(node):
        if stmt.start_byte >= steps[index].start_byte:
            break
        path = _destination(pf, target)
        if path == receiver or _receiver_field(receiver, path):
            return ""
    if field := _receiver_field(receiver, operand):
        return field
    local = re.split(r"[.\[]", operand, maxsplit=1)[0]
    for i, step in enumerate(steps[:index]):
        if (
            step.type == "short_var_declaration"
            and _text(step, "left").partition(",")[0] == local
            and (value := _one(step, "right"))
            and value.type in {"index_expression", "selector_expression"}
            and _dynamic_indices(pf, node, value)
        ):
            # A second assignment can switch the selected entry before the call.
            if any(re.search(rf"\b{re.escape(local)}\b", _text(s)) for s in steps[i + 1 : index]):
                return ""
            path = go_receiver_chain(value, pf.source)
            return _receiver_field(receiver, path + operand[len(local) :]) if path else ""
    return ""


def _member(value: Any, argument: str, suffix: str) -> str | None:
    """Locate the registered argument inside the value written to a field."""
    if _text(value) == argument:
        return suffix
    if _text(value, "operator") == "&":
        value = _field(value, "operand")
    if not value or value.type != "composite_literal" or suffix:
        return None
    entries = _parts(value, "body")
    if len(entries) == 1 and _text(entries[0]) == argument:
        # A positional literal must supply every field.
        return ".*"
    fields = [_text(e, "key") for e in entries if _text(e, "value") == argument]
    return "." + fields[0] if len(fields) == 1 and fields[0].isidentifier() else None


def _stores(pf: ParsedFile, node: Any, field: str, argument: str, suffix: str) -> bool:
    receiver = _text(_one(node, "receiver"), "name")
    found = False
    for step, target in _writes(node):
        path = _destination(pf, target)
        if path in (argument, receiver, argument + suffix):
            return False
        dest = _receiver_field(receiver, path)
        if not dest or not (field == dest or field.startswith((dest + ".", dest + "[]"))):
            continue
        if (
            found
            or _one(step, "left") is None
            or step.type != "assignment_statement"
            or not _dynamic_indices(pf, node, target)
        ):
            return False
        value = _one(step, "right")
        # Allocating the map before inserting the registered entry is
        # not a competing write to that entry.
        if field.startswith(dest + "[]") and _text(value, "function") == "make":
            continue
        member = _member(value, argument, suffix)
        if member == ".*":
            found = bool(re.fullmatch(r"\.\w+", field[len(dest) :]))
        else:
            found = member is not None and dest + member == field
        if not found:
            return False
    return found


def _registration_path(
    parsed: dict[str, ParsedFile], unique: dict[str, Symbol], registration: Symbol, field: str
) -> bool:
    # At most two wrappers, one of which may pack the input into an entry.
    owner = registration.qualified_name.rpartition("::")[0]
    suffix = ""
    for _ in range(3):
        pf = parsed[registration.path]
        node = _method_node(pf, registration.start_line)
        params = _parts(node, "parameters")
        if not params or not (argument := _text(params[0], "name")) or argument == "_":
            return False
        steps = _body(node)
        if steps and steps[0].type == "short_var_declaration" and len(steps) in (2, 3):
            local = _one(steps[0], "left")
            member = _member(_one(steps[0], "right"), argument, suffix)
            if (
                local
                and local.type == "identifier"
                and member
                and (len(steps) == 2 or _text(_returned(steps[2])) == _text(local))
            ):
                argument, suffix, steps = _text(local), member, steps[1:2]
        if len(steps) != 1 or steps[0].type != "expression_statement":
            return _stores(pf, node, field, argument, suffix)
        call = _one(steps[0])
        target = _field(call, "function")
        args = _parts(call, "arguments")
        if (
            not args
            or _text(args[0]) != argument
            or _text(target, "operand") != _text(_one(node, "receiver"), "name")
            or not (delegate := unique.get(f"{owner}::{_text(target, 'field')}"))
        ):
            return False
        registration = delegate
    return False


def _direct_call(step: Any) -> Any:
    if step.type == "expression_statement":
        return _one(step)
    if step.type == "short_var_declaration":
        return _one(step, "right")
    return _returned(step)


def _dispatch(
    parsed: dict[str, ParsedFile], action: CodeUnit, registration: Symbol, unique: dict[str, Symbol]
) -> str:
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
    source = _field(_field(call, "function"), "operand")
    if not source or not _dynamic_indices(pf, node, source):
        return ""
    operand = go_receiver_chain(source, pf.source)
    if not operand or not (field := _stored_field(pf, node, steps, index, operand)):
        return ""
    if not _registration_path(parsed, unique, registration, field):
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
    if any(go_build_constraint(data) for data in sources.values()):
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
    if not register or not (interface := _dispatch(parsed, pair.action, register, unique)):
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


def _prepare_parser() -> None:
    # Load the grammar while the child starts and Git reads the sources.
    # Only the caller that launched the child needs to load it.
    try:
        if bounded_parse.start_if_cold():
            lang_go._parser()
    except PermissionError as exc:
        # Only a refusal to read the repository should abort the search.
        raise graph._Gap("unavailable") from exc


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
        if not all(map(allow, paths)) or any(build_constrained(path, ()) for path in paths):
            return ranked, frozenset()
        files = await repo.file_rows_for_paths(org, ns, paths)
        read = script_bindings.verified_sources(org, ns, pin["git_head"]["value"], files, paths)
        if bounded_parse.cold():
            sources, _ = await read_beside(
                read, asyncio.to_thread(_prepare_parser), name="code.search.parser.cleanup"
            )
        else:
            sources = await read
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
