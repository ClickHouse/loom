"""Keep a Go update with two methods that observe the same receiver."""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import combinations

from server.code.app.search.go_context import _read
from server.code.app.search.go_evidence import (
    _QUOTED,
    _clean,
    _declaration,
    _lines,
    go_source,
    package_selector,
)
from server.code.app.search.go_method_path import _members, receiver_body
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name
from server.code.domain.units import CodeUnit

_SELECTOR = re.compile(r"(?<![\w.])(\w+)\.([A-Z]\w*)\b(?!\s*=(?!=))")


def _request(query: str, first: CodeUnit, anchor: CodeUnit) -> tuple[list[str], str, str] | None:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    package, member = package_selector(first)
    typ, _, name = member.partition("::")
    prose = _QUOTED.sub(" ", query)
    refs = dict.fromkeys((s[1], s[2]) for s in _SELECTOR.finditer(prose) if s[1] != package)
    if len(refs) != 3 or not typ.isidentifier() or not asks_for_behavior_source(query):
        return None
    obj, action = next(iter(refs))
    names = [method for _, method in refs]
    subject = " ".join(s for s in re.split(r"(?<=[.?!])\s+", prose) if s.endswith("?"))
    if (
        name not in names
        or any(receiver != obj for receiver, _ in refs)
        or not re.search(rf"\b{obj}\.{action}\(", prose)
        or any(not re.search(rf"\b{obj}\.{reader}\b", subject) for reader in names[1:])
        or re.search(r"\b(?:before|instead|without|except|rather|not)\b", prose, re.I)
        or not group_subject(subject, [], ())
    ):
        return None
    # Bind the local name to the type or its factory before following any fields.
    owner = first.symbol.rpartition("::")[0]
    if anchor.symbol == owner and anchor.kind == "class_skeleton":
        if not re.search(rf"(?<![\w.]){re.escape(package)}\.{typ}\b", prose) or not re.fullmatch(
            rf"type\s+{typ}\s+struct\s*{{[^{{}}]*}}", _clean(_lines(anchor))
        ):
            return None
    else:
        factory = bare_name(anchor.symbol)
        if (
            anchor.symbol != f"{owner.partition('::')[0]}::{factory}"
            or not (decl := _declaration(anchor))
            or not re.match(rf"func \w+\([^()]*\) \*{typ} {{", decl[1])
        ):
            return None
        prose, count = re.subn(
            rf"(?<![\w.]){obj}\s*(?:\b(?:with|from)\b|:=|=)\s*{re.escape(package)}\.{re.escape(factory)}\(",
            "it(",
            prose,
        )
        if count != 1:
            return None
    if re.search(rf"\b{obj}\s*:?=(?!=)", prose):
        return None
    # A package function with the same name is not another requested method.
    placement = re.sub(rf"(?<![\w.]){obj}\.(?:{'|'.join(names)})\b", "it", prose)
    if called_names(placement) - {"it"}:
        return None
    return [f"{owner}::{n}" for n in names], placement, subject


def _writer(unit: CodeUnit) -> tuple[str, str] | None:
    if (
        not (decl := _declaration(unit))
        or not decl[1].startswith(f"func ({decl[0]} *")
        or not (method := receiver_body(decl))
        or re.search(rf"(?<![\w.]){decl[0]}\b(?!\.)", method[1])
    ):
        return None
    return method


def _delegate(units: dict[str, CodeUnit], action: CodeUnit, fields: set[str]) -> CodeUnit | None:
    if len(fields) != 2 or not (method := _writer(action)):
        return None
    receiver, source = method
    # A callback can name a different write. Only follow a top-level call.
    helpers = []
    calls = list(re.finditer(rf"(?<![\w.]){receiver}\.([a-z]\w*)\(", source))
    if len(calls) > 12:
        return None
    for call in calls:
        prefix = source[: call.start()]
        if prefix.count("{") != prefix.count("}") or prefix.endswith(("go ", "defer ")):
            continue
        helper = units.get(f"{action.symbol.rpartition('::')[0]}::{call[1]}")
        if not helper or not (target := _writer(helper)):
            continue
        obj, body = target
        writes = set(re.findall(rf"(?<![\w.]){obj}\.(\w+)\s*=(?!=)", body))
        if (
            fields <= writes
            and not re.search(r"\b(?:func|go|defer)\b", body)
            and not any(re.search(rf"\b{receiver}\.{f}\b", source[call.end() :]) for f in fields)
        ):
            helpers.append(helper)
    return helpers[0] if len(helpers) == 1 else None


def _iterated(unit: CodeUnit) -> set[str]:
    if not (decl := _declaration(unit, visitor=True)) or not (method := receiver_body(decl)):
        return set()
    receiver, body = method
    callback = re.search(r"\((\w+) func\(", decl[1])
    if not callback or not (
        loop := re.search(
            rf"\bfor _, (\w+) := range ({receiver}\.)?(\w+) {{ {callback[1]}\(\1\) }} }}$", body
        )
    ):
        return set()
    prefix = body[: loop.start()]
    if re.search(rf"\b{callback[1]}\b", prefix):
        return set()
    if loop[2]:
        return {loop[3]}
    # Follow the local only when it always takes its value from the receiver.
    local = loop[3]
    fields = re.findall(rf"\b{local} = {receiver}\.(\w+)(?= [}};])", prefix)
    if len(re.findall(rf"\b{local}\b", prefix)) != len(fields) + 1 or f"var {local} " not in prefix:
        return set()
    return set(fields)


def _appenders(
    units: dict[str, CodeUnit], action: CodeUnit, left: set[str], right: set[str]
) -> CodeUnit | None:
    if not left or not right or left & right:
        return None
    owner = action.symbol.rpartition("::")[0]
    writers: dict[int, CodeUnit] = {}
    for symbol, unit in units.items():
        if (
            symbol.rpartition("::")[0] != owner
            or len(unit.body) > MAX_BODY_CHARS
            or not any(f".{field} = append(" in unit.body for field in left | right)
            or not (method := _writer(unit))
        ):
            continue
        obj, body = method
        added = set(re.findall(rf"(?<![\w.]){obj}\.(\w+) = append\({obj}\.\1,", body))
        for i, fields in enumerate((left, right)):
            if added & fields:
                if i in writers or re.search(r"\b(?:func|go|defer)\b", body):
                    return None
                writers[i] = unit
    if len(writers) != 2 or action not in writers.values() or writers[0] == writers[1]:
        return None
    return writers[1] if writers[0] == action else writers[0]


def select_go_observations(
    ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit]
) -> tuple[tuple[int, ...], str, str] | None:
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or ranked[0].symbol.count("::") != 2
        or not go_source(ranked[0].path)
        or any(u.namespace for u in duplicates)
        or not (request := _request(query, ranked[0], ranked[1]))
    ):
        return None
    names, placement, subject = request
    anchor = package_selector(ranked[1])
    if any(
        package_selector(u) == anchor and u.symbol != ranked[1].symbol and go_source(u.path)
        for u in (*ranked, *duplicates)
    ):
        return None
    units = _members(ranked[0], ranked, duplicates)
    if ranked[1].symbol not in units or not all(name in units for name in names):
        return None
    action, left, right = (units[name] for name in names)
    if (a := _read(units, left)) and (b := _read(units, right)):
        helper = _delegate(units, action, {a[0], b[0]})
    else:
        helper = _appenders(units, action, _iterated(left), _iterated(right))
    if not helper:
        return None
    selected = [action, helper, left, right]
    if any(
        a.path == b.path and a.start_line <= b.end_line and b.start_line <= a.end_line
        for a, b in combinations([ranked[1], *selected], 2)
    ):
        return None
    order = tuple(ranked.index(u) for u in selected)
    if max(order) >= _POOL_KEEP:
        return None
    return order, placement, subject
