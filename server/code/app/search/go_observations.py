"""Keep a Go update with two methods that observe the same receiver."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from itertools import combinations
from typing import NamedTuple

from server.code.app.search.go_context import _read
from server.code.app.search.go_evidence import (
    _QUOTED,
    _clean,
    _declaration,
    _lines,
    go_source,
    package_selector,
)
from server.code.app.search.go_method_path import _field, _members, receiver_body
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.units import CodeUnit

_SELECTOR = re.compile(r"(?<![\w.])(\w+)\.([A-Z]\w*)\b(?!\s*=(?!=))")


class _Request(NamedTuple):
    names: list[str]
    placement: str
    subject: str
    options: dict[str, bool]


def _request(query: str, first: CodeUnit, anchor: CodeUnit) -> _Request | None:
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
        # Another type can be the input to the receiver in the question.
        if (
            {s[2] for s in _SELECTOR.finditer(prose) if s[1] == package} != {typ}
            or re.search(rf"(?<![\w.]){obj}\b(?!\.\w)", prose)
            or not re.fullmatch(rf"type\s+{typ}\s+struct\s*{{[^{{}}]*}}", _clean(_lines(anchor)))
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
    options: dict[str, bool] = {}
    for setting in re.finditer(rf"(?<![\w.]){obj}\.(\w+)\s*=(?!=)\s*", prose):
        value = re.match(r"(true|false)\s*(?=[,.;?!]|$)", prose[setting.end() :])
        if setting[1] in options or not value:
            return None
        options[setting[1]] = value[1] == "true"
    return _Request([f"{owner}::{n}" for n in names], placement, subject, options)


def _writer(unit: CodeUnit) -> tuple[str, str] | None:
    if (
        not (decl := _declaration(unit))
        or not decl[1].startswith(f"func ({decl[0]} *")
        or not (method := receiver_body(decl))
        or re.search(rf"(?<![\w.]){decl[0]}\b(?!\.)", method[1])
    ):
        return None
    return method


def _writes(receiver: str, body: str) -> set[str]:
    return set(re.findall(rf"(?<![\w.]){receiver}\.(\w+)\s*=(?!=)", body))


def _direct_call(receiver: str, source: str, call: re.Match[str]) -> bool:
    # An enclosing call, index expression or closure can run after the helper.
    # The declaration check has already verified matching delimiters.
    prefix = source[: call.start()]
    if any(prefix.count(a) != prefix.count(b) for a, b in ("()", "[]", "{}")):
        return False
    # A closure can carry the receiver past the update. Account for every
    # literal and require its only use to be an argument of this call.
    if "func" in source:
        bindings = re.findall(r"\b(\w+)\s*:=\s*func\(", prefix)
        names = Counter(re.findall(r"\w+", source))
        args = source[call.end() :].partition(")")[0]
        arguments = {arg.strip() for arg in args.split(",")}
        if (
            len(bindings) != names["func"]
            or "(" in args
            or any(name not in arguments or names[name] != 2 for name in bindings)
        ):
            return False
    # A method saved from the receiver can be called later under any name.
    # Allow preceding calls, field initializers and direct range operands.
    for use in re.finditer(rf"(?<![\w.]){receiver}\.\w+", prefix):
        rest = prefix[use.end() :]
        if rest.startswith(("(", " = ")):
            continue
        if prefix[: use.start()].endswith("range ") and rest.startswith(" {"):
            continue
        return False
    return True


def _preserved(
    units: dict[str, CodeUnit], owner: str, receiver: str, tail: str, fields: set[str]
) -> bool:
    """A later method can replace the update, even when saved as a callback."""
    uses = list(re.finditer(rf"(?<![\w.]){receiver}\.(\w+)", tail))
    if len(uses) > 12:
        return False
    for use in uses:
        name = use[1]
        if name in fields:
            return False
        if not tail.startswith("(", use.end()):
            if not _field(units, owner, name, embedded=False):
                return False
            continue
        # A diagnostic can read a destination through a getter with a nil default.
        getter = units.get(f"{owner}::{name}")
        if (
            not tail.startswith("()", use.end())
            or not getter
            or not (decl := _declaration(getter))
            or not (method := receiver_body(decl))
        ):
            return False
        obj, body = method
        read = re.fullmatch(
            rf"(?:if {obj}\.\w+ == nil {{ return [\w.]+ }};? )?return {obj}\.(\w+) }}", body
        )
        if not read or read[1] in fields:
            return False
    return True


def _delegate(units: dict[str, CodeUnit], action: CodeUnit, fields: set[str]) -> CodeUnit | None:
    if len(fields) != 2 or not (method := _writer(action)):
        return None
    receiver, source = method
    owner = action.symbol.rpartition("::")[0]
    # A callback can name a different write. Only follow a top-level call.
    helpers = []
    calls = list(re.finditer(rf"(?<![\w.]){receiver}\.([a-z]\w*)\(", source))
    if len(calls) > 12 or re.search(r"\b(?:go|defer)\b", source):
        return None
    for call in calls:
        if not _direct_call(receiver, source, call):
            continue
        helper = units.get(f"{owner}::{call[1]}")
        if not helper or not (target := _writer(helper)):
            continue
        obj, body = target
        if (
            fields <= _writes(obj, body)
            and not re.search(r"\b(?:func|go|defer)\b", body)
            and _preserved(units, owner, receiver, source[call.end() :], fields)
        ):
            helpers.append(helper)
    return helpers[0] if len(helpers) == 1 else None


def _possible_writes(source: str) -> list[str]:
    """Count every selector on the left, including grouped and indexed targets."""
    writes: list[str] = []
    targets: list[str] = []
    previous = ""
    for token in re.findall(r"\n|\w+|[=!:<>]=|\S", source):
        # A newline after a comma or selector continues the same destination list.
        if token == "\n" and previous in {",", ".", "(", "[", "*"}:
            continue
        if token == "=":
            writes.extend(targets)
        if token in {"=", ":=", ";", "{", "}", "\n"}:
            targets.clear()
        elif previous == "." and token.isidentifier():
            targets.append(token)
        previous = token
    return writes


def _iterated(unit: CodeUnit, options: dict[str, bool]) -> str:
    if not (decl := _declaration(unit, visitor=True)) or not (method := receiver_body(decl)):
        return ""
    receiver, body = method
    callback = re.search(r"\((\w+) func\(", decl[1])
    if not callback or not (
        loop := re.search(
            rf"\bfor _, (\w+) := range ({receiver}\.)?(\w+) {{ {callback[1]}\(\1\) }} }}$", body
        )
    ):
        return ""
    prefix = body[: loop.start()]
    writes = set(_possible_writes(prefix))
    if re.search(rf"\b{callback[1]}\b", prefix) or options.keys() & writes:
        return ""
    field = loop[3] if loop[2] else _local_field(prefix, receiver, loop[3], options)
    return "" if field in writes else field


def _local_field(prefix: str, receiver: str, local: str, options: dict[str, bool]) -> str:
    # Follow the local only when it always takes its value from the receiver.
    declaration = rf"\bvar {local} \S+;? "
    assignment = rf"{local} = {receiver}\.(\w+)"
    if direct := re.search(declaration + assignment + " $", prefix):
        return direct[1]
    # A visitor can choose between two lists. Follow a literal option on
    # this receiver only when it identifies the branch that supplies the loop.
    branch = re.search(
        declaration + rf"if (!?){receiver}\.(\w+) {{ ([^{{}}]*{{[^{{}}]*}} )?"
        rf"{assignment} }} else {{ {assignment} }} $",
        prefix,
    )
    if not branch:
        return ""
    negated, option, preparation, yes, no = branch.groups()
    if option not in options:
        return ""
    if options[option] != bool(negated):
        # An intervening block can rebuild the list before it is read.
        return "" if preparation else yes
    return no


def _appenders(
    units: dict[str, CodeUnit],
    pool: Sequence[CodeUnit],
    action: CodeUnit,
    first: CodeUnit,
    second: CodeUnit,
    options: dict[str, bool],
) -> CodeUnit | None:
    left, right = _iterated(first, options), _iterated(second, options)
    if not left or not right or left == right:
        return None
    owner = action.symbol.rpartition("::")[0]
    writers: dict[str, CodeUnit] = {}
    fields = {left, right}
    observed = fields | options.keys()
    for unit in pool:
        if unnumbered(unit.symbol).rpartition("::")[0] != owner or not go_source(unit.path):
            continue
        if unit.elided or len(unit.body) > MAX_BODY_CHARS:
            return None
        if "*" not in unit.body and not any(field in unit.body for field in observed):
            continue
        if not (source := _clean(_lines(unit))):
            return None
        # Assigning through a pointer can replace the entire receiver,
        # even when the replacement mentions none of its fields.
        if re.search(r"(?:^|[;{,\n])\s*\(*\s*\*\s*\w+\s*\)*\s*(?:=(?!=)|,)", source):
            return None
        # A helper can redirect both visitors without writing either list.
        destinations = _possible_writes(source)
        if options.keys() & set(destinations):
            return None
        # A method that returns the receiver or lost a slot during deduplication
        # can still change the list. Require a single verified append per field.
        writes = [f for f in destinations if f in fields]
        if not writes:
            continue
        if (
            len(writes) != 1
            or writes[0] in writers
            or units.get(unit.symbol) is not unit
            or not (method := _writer(unit))
        ):
            return None
        obj, body = method
        field = writes[0]
        if not re.search(rf"(?<![\w.]){obj}\.{field} = append\({obj}\.{field},", body) or re.search(
            r"\b(?:func|go|defer)\b", body
        ):
            return None
        writers[field] = unit
    if len(writers) != 2 or action not in writers.values() or writers[left] == writers[right]:
        return None
    return writers[right] if writers[left] == action else writers[left]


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
    anchor = package_selector(ranked[1])
    if any(
        package_selector(u) == anchor and u.symbol != ranked[1].symbol and go_source(u.path)
        for u in (*ranked, *duplicates)
    ):
        return None
    units = _members(ranked[0], ranked, duplicates)
    if ranked[1].symbol not in units or not all(name in units for name in request.names):
        return None
    action, left, right = (units[name] for name in request.names)
    if (a := _read(units, left)) and (b := _read(units, right)):
        helper = _delegate(units, action, {a[0], b[0]})
    else:
        helper = _appenders(units, (*ranked, *duplicates), action, left, right, request.options)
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
    return order, request.placement, request.subject
