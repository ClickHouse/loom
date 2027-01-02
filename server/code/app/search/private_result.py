"""Follow a public JavaScript or TypeScript method's returned private call."""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from server.code.app.search.priors import is_generated_file
from server.code.app.search.script_evidence import (
    _CALL,
    _MAX_BODY,
    _MAX_READS,
    _MAX_UNITS,
    _NON_CODE,
    _children,
    _only,
    _production,
)
from server.code.app.search.script_factories import _checked, _Function
from server.code.app.search.script_options import _Function as _Method
from server.code.app.search.script_options import _parse
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units


class _Return(NamedTuple):
    method: _Method
    arguments: list[Any]
    lines: tuple[int, ...]


def _returned(entry: CodeUnit, name: str, st: _SearchState) -> _Return | None:
    """The private call that supplies the result and the lines that show it."""
    parsed = _parse(entry, st.result.budget)
    if not parsed or len(calls := parsed.arguments(name)) != 1:
        return None
    arguments = _children(calls[0])
    fn = _Function(_children(parsed.body), parsed.calls, entry.start_line)
    result = fn.result()
    if not result or fn.other_returns([]):
        return None
    # The parser surrounds a method with a class on its own line.
    first = entry.start_line - 1
    last = fn.steps[-1]
    returned = tuple(range(first + last.start_point[0], first + last.end_point[0] + 1))
    call = calls[0].parent
    if result == call:
        return _Return(parsed, arguments, returned)
    # An async operation can return the original promise after recording it.
    binding = call.parent
    if (
        result.type != "identifier"
        or binding.type != "variable_declarator"
        or binding.child_by_field_name("value") != call
    ):
        return None
    declaration = binding.parent
    kind = declaration.child_by_field_name("kind")
    target = binding.child_by_field_name("name")
    if (
        declaration in fn.steps
        and _only(declaration) == binding
        and kind
        and kind.type == "const"
        and target
        and target.type == "identifier"
        and target.text == result.text
    ):
        start = first + declaration.start_point[0]
        # Code between the call and return can change the caller's output object.
        return _Return(parsed, arguments, tuple(range(start, returned[-1] + 1)))
    return None


def _source(unit: CodeUnit) -> str:
    """Only comments can precede the indexed range, including a continuation note."""
    if not _production(unit) or unit.elided or unit.granularity != "unit":
        return ""
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line, kind=unit.kind)
    )
    if not lines:
        return ""
    source = "".join(lines)
    prefix = unit.body[: -len(source)].lstrip()
    while prefix:
        if prefix.startswith("//"):
            prefix = prefix.partition("\n")[2].lstrip()
        elif prefix.startswith("/*") and "*/" in prefix[2:]:
            prefix = prefix[2:].partition("*/")[2].lstrip()
        else:
            return ""
    return source


def _method(parts: list[CodeUnit]) -> CodeUnit | None:
    """Reassemble for parsing only. Serve the original ranked source range."""
    if len(parts) > 4 or sum(len(u.body) for u in parts) > 2 * _MAX_BODY:
        return None
    parts.sort(key=lambda u: u.start_line)
    head = parts[0]
    prefix = continuation_prefix("//")
    if head.body.startswith(prefix):
        return None
    code = ""
    previous = 0
    for u in parts:
        if (
            u.namespace
            or u.start_line < 1
            or (previous and (u.start_line != previous + 1 or not code.endswith("\n")))
            or not (source := _source(u))
        ):
            return None
        if previous:
            expected = prefix + code.partition("\n")[0].strip()[:160] + "\n"
            if u.body != expected + source:
                return None
        code += source
        previous = u.end_line
    return head.model_copy(update={"body": code, "end_line": previous})


def _owner(root: CodeUnit, pool: list[CodeUnit], public: str, private: str) -> int:
    owner = bare_name(root.symbol)
    # A method can be the only hit for another class with this spelling.
    for unit in pool:
        scope = unnumbered(unit.symbol).rpartition("::")[0]
        if (
            scope != root.symbol
            and bare_name(unnumbered(unit.symbol)) == public
            and _production(unit)
        ):
            return 0
        if (
            scope.count("::") == 1
            and bare_name(unnumbered(scope)) == owner
            and (unit.path != root.path or unnumbered(scope) != root.symbol)
            and _production(unit)
        ):
            return 0
    outlines = [
        u for u in pool if u.kind == "class_skeleton" and bare_name(unnumbered(u.symbol)) == owner
    ]
    if not outlines or len(outlines) > _MAX_READS:
        return 0
    end = 0
    bodies = []
    for u in sorted(outlines, key=lambda u: u.start_line):
        if (
            u.path != root.path
            or u.elided
            or u.granularity != "unit"
            or not 0 < u.start_line <= u.end_line
            or len(u.body) > _MAX_BODY
        ):
            return 0
        # A TypeScript interface can merge types into the class. It has
        # no implementation and cannot supply a private method at runtime.
        if u.symbol != root.symbol:
            if (
                end
                and u.start_line > end
                and u.path.endswith((".ts", ".mts", ".cts"))
                and re.match(
                    rf"(?:export (?:default )?)?interface {re.escape(owner)}\b",
                    _NON_CODE.sub(" ", u.body).lstrip(),
                )
            ):
                continue
            return 0
        if end:
            if u.start_line != end + 1 or not u.body.startswith(continuation_prefix("//")):
                return 0
        elif u is not root:
            return 0
        bodies.append(u.body)
        end = u.end_line
    outline = _NON_CODE.sub(" ", "\n".join(bodies)).strip()
    if not re.match(
        rf"(?:export\s+(?:default\s+)?)?class\s+{re.escape(owner)}\b", outline
    ) or not outline.endswith("}"):
        return 0
    # The method body may be the only ranked overload. Check both names
    # against the signatures retained in the class as well.
    for name in (public, private):
        if (
            len(
                re.findall(
                    rf"(?m)^[ \t]*(?:(?:public|async|override)\s+)*{re.escape(name)}\s*[(<]",
                    outline,
                )
            )
            != 1
        ):
            return 0
    return end


def _on_owner(setup: str, owner: str) -> bool:
    # Only the setup can bind a bare call. An argument or a later
    # question about the result can mention a different class.
    receivers = re.findall(
        r"\b(?i:on|in|with|using|given|use|have) (?:[a-z][\w-]* ){0,4}([A-Z]\w*)\b",
        setup,
    )
    return set(receivers) == {owner} and not (
        set(re.findall(r"\b[A-Z]\w+\b", setup))
        - {owner, "On", "In", "With", "Using", "Given", "What", "How", "When"}
    )


def _pair(ranked: list[CodeUnit], duplicates: list[CodeUnit], query: str) -> tuple[int, int] | None:
    from server.code.app.search.function_question import _QUOTED_INPUT, asks_for_behavior_source

    root = ranked[0]
    if (
        root.kind != "class_skeleton"
        or root.symbol.count("::") != 1
        or len(ranked) + len(duplicates) > _MAX_UNITS
        or len(query) > 2048
        or "`" in query
        or not query.endswith("?")
        or is_generated_file(root.path)
        or any(u.namespace for u in duplicates)
    ):
        return None
    owner = bare_name(root.symbol)
    prose = _QUOTED_INPUT.sub("''", query)
    calls = list(_CALL.finditer(prose))
    if (
        not owner.isidentifier()
        or not calls
        or len(calls) != prose.count("(")
        or len(calls) != prose.count(")")
        or any(m[1] is not None or m[2] != calls[0][2] for m in calls)
        or not _on_owner(prose[: calls[0].start()], owner)
        or re.search(rf"(?:[.#]|\bnew\s+){calls[0][2]}\s*\(", prose)
        or re.search(r"\)\s+(?:on|of|against|via)\b", prose)
        or re.search(rf"\b(?:{owner}|{calls[0][2]})\s*=(?!=)", prose)
        or not asks_for_behavior_source(query)
    ):
        return None
    pool = ranked + duplicates
    target = f"{root.symbol}::{calls[0][2]}"
    entries = [
        i for i, u in enumerate(pool) if u.path == root.path and unnumbered(u.symbol) == target
    ]
    if len(entries) != 1 or entries[0] >= len(ranked):
        return None
    entry = ranked[entries[0]]
    if entry.symbol != target or not _production(entry) or len(entry.body) > _MAX_BODY:
        return None
    private = set(re.findall(r"\bthis\.(#\w+)\b", entry.body))
    helpers = [
        i
        for i, u in enumerate(ranked)
        if u.path == entry.path
        and u.symbol.rpartition("::")[0] == root.symbol
        and bare_name(u.symbol) in private
        and u.via == "both"
    ]
    if len(helpers) != 1:
        return None
    index = helpers[0]
    return entries[0], index


async def private_result(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[tuple[int, ...], str]:
    """Only parse a pair of methods from one named class and one unambiguous call."""
    from server.code.app.search.function_question import group_subject, result_subject

    pair = _pair(ranked, duplicates, query)
    if not pair:
        return (), ""
    subject = result_subject(query)
    if not group_subject(subject, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in pair)):
        return (), ""
    entry, helper = (ranked[i] for i in pair)

    def verify() -> tuple[int, ...]:
        pool = ranked + duplicates
        end = _owner(ranked[0], pool, bare_name(entry.symbol), bare_name(helper.symbol))
        parts = [u for u in pool if u.path == entry.path and unnumbered(u.symbol) == helper.symbol]
        if (
            not end
            or not parts
            or any(
                u.symbol != helper.symbol
                or not (u.end_line < entry.start_line or u.start_line > entry.end_line)
                for u in parts
            )
            or any(
                not ranked[0].start_line < u.start_line <= u.end_line <= end
                for u in [entry, *parts]
            )
        ):
            return ()
        whole = _method([entry])
        if not whole or not _returned(whole, bare_name(helper.symbol), st):
            return ()
        method = _method(parts)
        return pair if method and _parse(method, st.result.budget) else ()

    return await _checked(st, verify, "private method"), subject


def fit_private(
    page: list[CodeUnit],
    group: tuple[int, ...],
    budget: int,
) -> tuple[list[CodeUnit], int] | None:
    """Keep each physical line when copied context crowds out a returned private call."""
    public, private = (page[i] for i in group)
    if (
        not bare_name(private.symbol).startswith("#")
        or public.path != private.path
        or public.symbol.rpartition("::")[0] != private.symbol.rpartition("::")[0]
    ):
        return None
    trial = page.copy()
    for i in group:
        unit = page[i]
        if not (body := _source(unit)):
            return None
        if body != unit.body:
            trial[i] = unit.model_copy(update={"body": body})
    if trial == page:
        return None
    units, used = budget_units(trial, budget, body_group=group)
    if len(units) != len(page) or any(not units[i].body or units[i].elided for i in group):
        return None
    return units, used
