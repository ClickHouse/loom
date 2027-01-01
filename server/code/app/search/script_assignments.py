"""Reserve space for the factory that installs methods on a script API."""

from __future__ import annotations

import re
from typing import Any

from server.code.app.search.called_helpers import _SCRIPT
from server.code.app.search.priors import is_generated_file
from server.code.app.search.related_methods import _eligible, _one_definition
from server.code.app.search.script_evidence import (
    _LOOKUP,
    _MAX_BODY,
    _MAX_UNITS,
    _children,
    _only,
    _production,
)
from server.code.app.search.script_factories import _checked, factory_declaration
from server.code.app.search.script_options import _parse
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.lang_typescript_nodes import _unwrap
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

_CALL = re.compile(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*(?:\.[a-z]\w*)?)\s*\(\s*\)")
_FUNCTION = {"function_expression", "arrow_function", "function"}


def _requested(query: str) -> set[str]:
    # A setup can include calls on inputs that are unrelated to the observed API.
    request = " ".join(s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?"))
    calls = _CALL.findall(request)
    if (
        not 2 <= len(calls) <= 4
        or len(calls) != request.count("(")
        or len({obj for obj, _ in calls}) != 1
        or re.search(rf"\. *{calls[0][0]}\.", query)
    ):
        return set()
    return {path for _, path in calls}


def _factory(decl: Any, name: str) -> Any:
    if decl.type == "function_declaration":
        fn = decl
    else:
        kind = decl.child_by_field_name("kind")
        decl = _only(decl)
        if not kind or kind.type != "const" or not decl or decl.type != "variable_declarator":
            return None
        fn = _unwrap(decl.child_by_field_name("value"))
        if not fn or fn.type != "arrow_function":
            return None
    if not (binding := decl.child_by_field_name("name")) or binding.text != name.encode():
        return None
    # The inner arrow of a curried factory receives the API object.
    body = _unwrap(fn.child_by_field_name("body"))
    return body if body and body.type == "arrow_function" else fn


def _methods(key: str, value: Any) -> dict[str, Any]:
    if value.type in _FUNCTION:
        return {key: value}
    result = {}
    if value.type == "object":
        for member in _children(value):
            if member.type != "pair" or not (prop := member.child_by_field_name("key")):
                return {}
            if prop.type != "property_identifier":
                return {}
            path = f"{key}.{prop.text.decode()}"
            fn = _unwrap(member.child_by_field_name("value"))
            if path in result or not fn or fn.type not in _FUNCTION:
                return {}
            result[path] = fn
    return result


def _installed(fn: Any, last: int, requested: set[str]) -> tuple[bytes, Any, set[str]] | None:
    assignments: dict[bytes, dict[str, Any]] = {}
    for step in _children(fn.child_by_field_name("body")):
        if step.type != "expression_statement" or not (expr := _only(step)):
            continue
        if expr.type != "assignment_expression":
            continue
        target = expr.child_by_field_name("left")
        if not target or target.type != "member_expression":
            continue
        obj = _unwrap(target.child_by_field_name("object"))
        value = _unwrap(expr.child_by_field_name("right"))
        prop = target.child_by_field_name("property")
        if not obj or obj.type != "identifier" or not prop or not value:
            continue
        props = assignments.setdefault(obj.text, {})
        key = prop.text.decode()
        if key in props:
            return None
        props[key] = value

    matches = []
    for obj, props in assignments.items():
        visible = {
            path
            for key, value in props.items()
            for path, method in _methods(key, value).items()
            if path in requested
            and (body := method.child_by_field_name("body"))
            and body.start_point[0] < last
        }
        if len(visible) >= 2:
            matches.append((obj, visible))
    if len(matches) != 1:
        return None
    receiver, methods = matches[0]
    params = _children(fn.child_by_field_name("parameters"))
    if single := fn.child_by_field_name("parameter"):
        params = [single]
    for param in params:
        pattern = param.child_by_field_name("pattern") or param
        if pattern.type == "identifier" and pattern.text == receiver:
            return receiver, pattern, methods
    return None


def _verified(unit: CodeUnit, duplicates: list[CodeUnit], names: set[str]) -> set[str]:
    if not (parsed := factory_declaration(unit, duplicates)):
        return set()
    decl, calls, first = parsed
    fn = _factory(decl, bare_name(unit.symbol))
    if (
        not fn
        or first != unit.start_line
        or not (installed := _installed(fn, unit.end_line - first, names))
    ):
        return set()
    obj, param, methods = installed
    sites = calls._occurrences(obj)
    # Require one simple parameter. A local declaration or reassignment
    # can put the observed writes on an unrelated object.
    if (
        not sites
        or sites[0] != param
        or any(
            site.parent.type not in {"member_expression", "as_expression", "arguments"}
            for site in sites[1:]
        )
    ):
        return set()
    return methods


def _getter(
    unit: CodeUnit, name: str, related: set[str], deadline: Budget | None
) -> CodeUnit | None:
    """A factory can return the other accessor as a shorthand property."""
    # A class method needs a synthetic wrapper, so its parse rows are not source rows.
    if unit.symbol.count("::") != 1 or not (factory := _parse(unit, deadline, entry=True)):
        return None
    steps = _children(factory.body)
    if not steps or steps[-1].type != "return_statement":
        return None
    result = _unwrap(_only(steps[-1]))
    if not result or result.type != "identifier":
        return None
    bindings = factory.calls._occurrences(result.text)
    if (
        not bindings
        or bindings[-1] != result
        or any(ref.parent.type != "arguments" for ref in bindings[1:-1])
    ):
        return None
    decl = bindings[0].parent
    if (
        decl.type != "variable_declarator"
        or decl.child_by_field_name("name") != bindings[0]
        or decl.parent not in steps
        or decl.parent.type != "lexical_declaration"
        or decl.parent.child_by_field_name("kind").type != "const"
        or not (obj := _unwrap(decl.child_by_field_name("value")))
        or obj.type != "object"
    ):
        return None
    props = _children(obj)
    if any(p.type != "shorthand_property_identifier" for p in props):
        return None
    keys = [p.text.decode() for p in props]
    if keys.count(name) != 1 or not related.intersection(keys):
        return None
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines:
        return None
    for step in steps[: steps.index(decl.parent)]:
        if (
            step.type != "lexical_declaration"
            or step.child_by_field_name("kind").type != "const"
            or not (source := _only(step))
            or not (key := source.child_by_field_name("name"))
            or key.text != name.encode()
            or not (fn := source.child_by_field_name("value"))
            or fn.type != "arrow_function"
            or fn.child_by_field_name("parameter")
            or _children(fn.child_by_field_name("parameters"))
            or step.start_point[0] != step.end_point[0]
        ):
            continue
        line = step.start_point[0]
        if line >= len(lines) or lines[line].strip().encode() != step.text:
            return None
        at = unit.start_line + line
        return unit.model_copy(
            update=dict(
                body=lines[line],
                start_line=at,
                end_line=at,
                signature="",
                description="",
                granularity="window",
            )
        )
    return None


def _candidate(ranked: list[CodeUnit], duplicates: list[CodeUnit], names: set[str]) -> int | None:
    candidates = []
    for i, u in enumerate([*ranked, *duplicates]):
        if not _production(u):
            continue
        if len(u.body) > _MAX_BODY or u.namespace:
            return None
        hits = {path for path in names if all(key in u.body for key in path.split("."))}
        if len(hits) >= 2 and all("." not in path for path in names - hits):
            candidates.append(i)
    if len(candidates) != 1 or (index := candidates[0]) >= _FIRST_PAGE:
        return None
    return index


async def select_methods(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[int, CodeUnit | None] | None:
    """Only change body priority for a unique implementation already on this page."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    if (
        len(ranked) < 2
        or ranked[0].kind != "class_skeleton"
        or not ranked[0].path.endswith(_SCRIPT)
        or st.definition_rows
        or "called_helpers_ms" in st.work
        or len(ranked) + len(duplicates) > _MAX_UNITS
        or len(query) > 2048
    ):
        return None
    query = " ".join(query.split())
    if (
        not query.endswith("?")
        or "~~~" in query
        or "```" in query
        or len(names := _requested(query)) < 2
        or not _eligible(st, ranked, query)
        or not asks_for_behavior_source(query)
        or _LOOKUP.search(query)
        or is_generated_file(ranked[0].path)
    ):
        return None
    if (index := _candidate(ranked, duplicates, names)) is None:
        return None
    unit = ranked[index]
    page = st.result.units
    if (
        (page and (index >= len(page) or not page[index].elided))
        or unit.path != ranked[0].path
        or unit.via != "both"
        or unit.symbol.count("::") != 1
        or unnumbered(unit.symbol) != unit.symbol
        or not unit.unit_id
        or len({u.unit_id for u in ranked}) != len(ranked)
        or not _one_definition(unit, duplicates, python_parts=False)
        or not group_subject(query, ranked[:_FIRST_PAGE], (unit.unit_id,))
    ):
        return None
    getters: list[CodeUnit] = []

    def select() -> tuple[int, ...]:
        if not (found := _verified(unit, duplicates, names)):
            return ()
        if missing := names - found:
            if len(missing) != 1 or not (name := missing.pop()).isidentifier():
                return ()
            # A parser timeout on a competing factory cannot establish uniqueness.
            candidates = [
                other
                for other in ranked[:_FIRST_PAGE]
                if other is not unit
                and other.unit_id
                and other.via == "both"
                and _production(other)
                and name in other.body
                and any(key in other.body for key in found if "." not in key)
                and not is_generated_file(other.path)
                and _one_definition(other, duplicates, python_parts=False)
            ]
            if len(candidates) != 1 or (page and candidates[0] not in ranked[: len(page)]):
                return ()
            if not (getter := _getter(candidates[0], name, found, st.result.budget)):
                return ()
            getters.append(getter)
        return (index,)

    if await _checked(st, select, "script methods"):
        return index, getters[0] if getters else None
    return None


async def fit_assignments(
    st: _SearchState, ranked: list[CodeUnit], query: str, budget: int
) -> tuple[list[CodeUnit], int] | None:
    """Never displace the other requested getter to show a method assignment."""
    page = st.result.units
    if (
        st.script_parts is None
        or not 2 <= len(page) <= _FIRST_PAGE
        or not any(u.elided for u in page)
    ):
        return None
    selected = await select_methods(st, ranked, query, st.script_parts)
    if not selected:
        return None
    index, getter = selected
    units, cost = budget_units(ranked[: len(page)], budget, body_group=(index,))
    if len(units) != len(page) or not units[index].body:
        return None
    if getter:
        for i, card in enumerate(units):
            if card.unit_id != getter.unit_id:
                continue
            if card.elided:
                cost += estimate_unit_tokens(getter) - estimate_unit_tokens(card)
                if cost > budget:
                    return None
                units[i] = getter
            break
        else:
            return None
    return units, cost
