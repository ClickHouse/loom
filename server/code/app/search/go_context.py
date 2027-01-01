"""Keep a Go field write beside the two calls that pass and observe its owner."""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import combinations

from server.code.app.search.go_evidence import _QUOTED, _declaration, go_source, package_selector
from server.code.app.search.go_method_path import _field, _members, receiver_body
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit

_CALL = re.compile(r"(?<![\w.])([a-z]\w*)\.([A-Z]\w*)\(([^()]*)\)")


def _request(query: str, front: list[CodeUnit]) -> tuple[list[CodeUnit], str, int] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    # Keep argument positions, including quoted strings containing commas.
    prose = _QUOTED.sub("0", query)
    calls = list(_CALL.finditer(prose))
    if len(calls) != 3 or prose.count("(") != 3 or prose.count(")") != 3:
        return None
    factory, action, read = calls
    obj = read[1]
    args = action[3].split(",")
    names = {bare_name(u.symbol): u for u in front}
    if (
        len({m[2] for m in calls}) != 3
        or names.keys() != {m[2] for m in calls}
        or len({m[1] for m in calls}) != 3
        or factory[3].strip()
        or read[3].strip()
        or args[0].strip() != obj
        or not re.search(rf"(?<![\w.]){obj}\s*(?:\bfrom\b|:=|=)\s*$", prose[: factory.start()])
        or len(re.findall(rf"\b{obj}\b", prose)) != 3
        or re.search(r"\b(?:before|instead|without|rather|not|except)\b", prose, re.I)
        or re.search(rf"\b{action[1]}\s*(?:\.\w|:?=)", _CALL.sub(" ", prose))
        or not asks_for_behavior_source(query)
    ):
        return None
    # A setup sentence can describe what the application defines. Only
    # retain the requests when reserving space for the named methods.
    subject = " ".join(s for s in re.split(r"(?<=[.?!])\s+", prose) if s.endswith("?"))
    if read[0] not in subject or not group_subject(subject, front, tuple(u.unit_id for u in front)):
        return None
    units = [names[m[2]] for m in calls]
    if package_selector(units[0]) != (factory[1], factory[2]):
        return None
    return units, subject, len(args)


def _method(unit: CodeUnit, typ: str, arity: int) -> tuple[str, str, str] | None:
    if not (decl := _declaration(unit)) or not (method := receiver_body(decl)):
        return None
    receiver, body = method
    match = re.search(rf"\) \w+\((\w+) \*{typ}((?:,[^()]*)?)\)", decl[1].partition("{")[0])
    if not match or match[2].count(",") + 1 != arity:
        return None
    # The argument may be forwarded or accessed directly. An alias,
    # reassignment or delayed call can change which value gets updated.
    arg = match[1]
    uses = re.sub(rf"(\.\w+\(\s*){arg}(?=[,)])", r"\1", body)
    if arg == "_" or re.search(rf"\b(?:func|go|defer)\b|\b(?:{receiver}|{arg})\b(?!\.)", uses):
        return None
    return receiver, arg, body


def _writer(
    units: dict[str, CodeUnit], caller: CodeUnit, typ: str, observed: str, arity: int
) -> CodeUnit | None:
    if not (method := _method(caller, typ, arity)):
        return None
    receiver, arg, body = method
    calls = re.findall(rf"(?<![\w.]){receiver}\.(\w+)\.(\w+)\(\s*{arg}((?:,[^()]*)?)\)", body)
    if len(calls) != 1 or re.search(rf"\b{arg}\.{observed}\b", body):
        return None
    field, name, rest = calls[0]
    if len(re.findall(rf"\b{receiver}\.{field}\b", body)) != 1:
        return None
    owner = _field(units, caller.symbol.rpartition("::")[0], field, embedded=False)
    writer = units.get(f"{owner}::{name}")
    if not owner or not writer or not (target := _method(writer, typ, rest.count(",") + 1)):
        return None
    # An update can pass the old field to a function such as append.
    # A second destination or an address taken elsewhere can replace it.
    ref = rf"(?<![\w.]){target[1]}\.{observed}\b"
    uses = re.sub(rf"(?<=\w)\(\s*{ref}\s*(?=[,)])", "(", target[2])
    write = re.search(rf"{ref}\s*=(?!=)", uses)
    if not write or uses[: write.start()].rstrip().endswith(","):
        return None
    return writer if len(re.findall(ref, uses)) == 1 else None


def _returns_local(code: str, name: str) -> bool:
    """Follow one outer binding through calls that consume its previous value."""
    body = code.partition("{")[2]
    # Keep statement boundaries. A later short declaration can shadow an
    # outer local, and any position in a multiple assignment can replace it.
    word = re.compile(rf"\b{name}\b")
    uses = [m for m in re.finditer(r"[^;{}\n]+", body) if word.search(m[0])]
    if len(uses) < 2 or re.search(rf",\s*{name}\b", body):
        return False
    before = body[: uses[0].start()]
    if (
        before.count("{") != before.count("}")
        or not uses[0][0].strip().startswith(f"{name} := ")
        or uses[-1][0].strip() != f"return {name}"
    ):
        return False
    update = re.compile(rf"{name} = [\w.]+\({name}(?:,[\w. ]*)?\)|if {name} (?:==|!=)(?: [\w.]+)?")
    return all(update.fullmatch(" ".join(m[0].split())) for m in uses[1:-1])


def _read(units: dict[str, CodeUnit], reader: CodeUnit) -> tuple[str, list[CodeUnit]] | None:
    if (
        not (decl := _declaration(reader))
        or not (method := receiver_body(decl))
        or not re.search(r"\) \w+\(\)", decl[1].partition("{")[0])
    ):
        return None
    receiver, body = method
    if re.search(rf"\bfunc\b|\b{receiver}\b(?!\.| (?:==|!=) nil\b)", body):
        return None
    # Ignore a field passed to an unrelated call. Follow a direct return
    # or the local it returns, including a bare call that computes it.
    result = re.search(r"\breturn (\w+) }$", body)
    if result and not _returns_local(decl[1], result[1]):
        return None
    output = rf"\b{result[1]} :?= " if result else r"\breturn "
    fields = re.findall(rf"{output}(?:[\w.]+\(\s*)?{receiver}\.(\w+)\b(?!\()", body)
    if len(fields) != 1 or len(re.findall(rf"\b{receiver}\.{fields[0]}\b", body)) != 1:
        return None
    calls = re.findall(rf"{output}([a-z]\w*)\(", body)
    if len(calls) == 1 and not re.search(rf"\b{calls[0]}\b(?!\()", body):
        helper = units.get(f"{reader.symbol.partition('::')[0]}::{calls[0]}")
        if helper and helper.path == reader.path and _declaration(helper):
            return fields[0], [helper]
    return fields[0], []


def select_go_context(
    ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit]
) -> tuple[tuple[int, ...], str] | None:
    front = ranked[:3]
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or any(u.kind != "function" or u.via != "both" for u in front)
        or not (request := _request(query, front))
        or any(u.namespace for u in duplicates)
    ):
        return None
    (factory, caller, reader), subject, arity = request
    names = {bare_name(u.symbol) for u in front}
    if any(
        bare_name(unnumbered(u.symbol)) in names and go_source(u.path)
        for u in (*ranked[3:], *duplicates)
    ):
        return None
    units = _members(reader, ranked, duplicates)
    typ = bare_name(reader.symbol.rpartition("::")[0])
    if (
        any(u.symbol not in units for u in front)
        or not (read := _read(units, reader))
        or not (constructor := _declaration(factory))
        or not re.match(rf"func \w+\(\) \*{typ} {{", constructor[1])
    ):
        return None
    observed, helpers = read
    if not (writer := _writer(units, caller, typ, observed, arity)):
        return None
    selected = [reader, caller, factory, writer, *helpers]
    if any(
        a.path == b.path and a.start_line <= b.end_line and b.start_line <= a.end_line
        for a, b in combinations(selected, 2)
    ):
        return None
    return tuple(ranked.index(u) for u in selected), subject
