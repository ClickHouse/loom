"""Keep a Go method with a related call on the same value or a named field."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from typing import NamedTuple

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.go_evidence import (
    _QUOTED,
    _clean,
    _declaration,
    _lines,
    go_source,
    package_selector,
)
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.units import CodeUnit


class GoPath(NamedTuple):
    selected: tuple[int, int]
    fixed: int
    query: str
    subject: str


def _question(query: str) -> tuple[str, str] | None:
    # The shared question parser imports search.
    from server.code.app.search.function_question import _LOCATION, group_subject

    if (
        len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or any(mark in query for mark in ("~~~", "```", "::", "->"))
    ):
        return None
    prose = _QUOTED.sub(" ", query)
    # First-person setup can explain the task without asking for its documentation.
    request = re.sub(
        r"^(?:I(?:'m| am)|We(?:'re| are)) [^?.()]*\bdocumentation\b[^?.()]*\. ", "", prose
    )
    if (
        request.count("(") != request.count(")")
        or not asks_for_implementation(request)
        or _LOCATION.search(prose)
        or re.search(r"\b(?:definitions?|usage|examples?)\b", prose, re.I)
        or not (
            asks_about_behavior(request)
            or re.search(
                r"\b(?:what|which) (?:are|[^?]{0,80}\b(?:order|returns?|runs?))\b", request, re.I
            )
        )
    ):
        return None
    # In "which handlers does x.Get() return?", handlers are the result.
    subject = re.sub(
        r"\b(?:which|what) \w+ does (?=\w+\.\w+\([^()]*\) (?:return|list|yield|report)\b)",
        "",
        prose,
        flags=re.I,
    )
    return (prose, subject) if group_subject(subject, [], ()) else None


def _selectors(first: CodeUnit, owner: str, prose: str) -> list[tuple[str, ...]]:
    from server.code.app.answer_excerpts import called_names

    names, _ = spelled_names(prose, _MAX_NAMES + 1)
    package, _, typ = owner.rpartition("::")
    selectors = [p for p in names if len(p) > 1 and p[0] != bare_name(package)]
    if len(names) > _MAX_NAMES or not 1 <= len(selectors) <= 2 or any(len(p) > 2 for p in names):
        return []
    instance = selectors[0][0]
    if instance not in {typ, typ.lower()}:
        return []
    # An earlier configuration call can start a chain on the same type.
    if len(selectors) == 1 and first.kind == "function":
        setup = re.escape(bare_name(first.symbol))
        prose, count = re.subn(rf"(?<![\w.]){setup}\([^()]*\)(?:\.\w+\([^()]*\))*", " ", prose)
        if not count:
            return []
    for obj, name in selectors:
        if obj != instance or not name[0].isupper():
            return []
        prose, count = re.subn(rf"(?<![\w.]){obj}\.{name}\(", " ", prose)
        if not count and (instance != typ or len(selectors) > 1):
            return []
    return [] if called_names(prose) else selectors


def _members(
    first: CodeUnit, ranked: list[CodeUnit], duplicates: Sequence[CodeUnit]
) -> dict[str, CodeUnit]:
    # A second definition or a continuation may have lost a slot during deduplication.
    counts = Counter(unnumbered(u.symbol) for u in (*ranked, *duplicates))
    package = first.symbol.partition("::")[0]
    directory = first.path.rpartition("/")[0]
    paths = {u.path for u in ranked if u.path.rpartition("/")[0] == directory}
    sources = {p for p in paths if go_source(p)}
    return {
        u.symbol: u
        for u in ranked
        if u.symbol.startswith(package + "::") and counts[u.symbol] == 1 and u.path in sources
    }


def _field(units: dict[str, CodeUnit], owner: str, field: str, *, embedded: bool = True) -> str:
    """Resolve a named field directly or through a single embedded local struct."""
    shape = units.get(owner)
    package, _, typ = owner.rpartition("::")
    if not shape or shape.kind != "class_skeleton":
        return ""
    match = re.fullmatch(
        rf"type\s+{re.escape(typ)}\s+struct\s*{{([^{{}}]*)}}", _clean(_lines(shape))
    )
    if not match:
        return ""
    fields = [line.strip() for line in match[1].splitlines() if line.strip()]
    for line in fields:
        if named := re.fullmatch(rf"{re.escape(field)}\s+\*?(\w+)", line):
            return f"{package}::{named[1]}"
    bases = [line.lstrip("*") for line in fields if len(line.split()) == 1]
    if (
        embedded
        and len(bases) == 1
        and bases[0].isidentifier()
        and not re.search(rf"\b{re.escape(field)}\b", match[1])
    ):
        return _field(units, f"{package}::{bases[0]}", field, embedded=False)
    return ""


def receiver_body(decl: tuple[str, str]) -> tuple[str, str] | None:
    """A selector on a shadowed variable can name another type."""
    receiver, code = decl
    body = code.partition("{")[2]
    if receiver in {"", "_"} or re.search(
        rf"\b{receiver}(?:\s*,\s*\w+)*(?:\s*:?=(?!=)|[ \t]+[\w*\[<])", body
    ):
        return None
    return receiver, body


def _private(units: dict[str, CodeUnit], root: CodeUnit, decl: tuple[str, str]) -> CodeUnit | None:
    if not (method := receiver_body(decl)):
        return None
    receiver, body = method
    receiver_type, _, name = root.symbol.rpartition("::")
    # A matching spelling alone cannot tie two declarations to each other.
    # Check the type at each selector in the call, including promoted fields.
    # A selector can continue on the next line or after a comment.
    body = " ".join(body.split()).replace(" .", ".").replace(". ", ".").replace(" (", "(")
    calls = re.finditer(rf"(?<![\w.]){receiver}((?:\.\w+)*)\.(\w+)\(", body)
    forwards = re.fullmatch(r"\s*return [\w.]+\([^()]*\)\s*}", body)
    target = None
    for m in calls:
        if not m[2][0].islower() or (not forwards and m[2].casefold() != name.casefold()):
            continue
        # Each branch starts from the same receiver. A fallback can call a
        # different implementation with the same method name.
        if m[1].count(".") > 2:
            return None
        owner = receiver_type
        for field in m[1].split(".")[1:]:
            owner = _field(units, owner, field)
            if not owner:
                return None
        found = units.get(f"{owner}::{m[2]}")
        if found is None or (target is not None and target is not found):
            return None
        target = found
    return target


def _pair_query(query: str, instance: str) -> str:
    # "I set ... and call x.F()" names the input. Keep questions about other callers.
    parts = re.split(r"(?<=[.?!])\s+", query)
    for i, part in enumerate(parts):
        if re.match(r"(?:(?:if|when) )?(?:I|we)\b", part, re.I):
            call = rf"(?=(?:call|invoke) {instance}\.)"
            part = re.sub(rf"\b(I|we) then {call}", r"\1 ", part)
            parts[i] = re.sub(rf"\band {call}", "and I ", part)
    return " ".join(parts)


def _forwarded_field(root: CodeUnit, peer: CodeUnit, name: str, argument: bool) -> str:
    """Match a direct return through the field, including both method signatures."""
    caller, other = _declaration(root), _declaration(peer)
    if not caller or not other or caller[0] in {"", "_"}:
        return ""
    receiver, code = caller
    header = re.compile(rf"\)\s+{name}\s*\(\s*(?:(\w+)\s+(\*?[\w.]+))?\s*\)\s+(\*?[\w.]+)\s*$")
    first = header.search(code.partition("{")[0])
    second = header.search(other[1].partition("{")[0])
    if (
        not first
        or not second
        or bool(first[1]) != argument
        or first.groups()[1:] != second.groups()[1:]
    ):
        return ""
    body = code.partition("{")[2]
    if re.search(rf"\b{receiver}(?:\s*,\s*\w+)*(?:\s*:?=(?!=)|[ \t]+[\w*\[<])", body):
        return ""
    # The field can be an interface. Only offer the second implementation
    # when the question itself supplies the concrete type for that field.
    body = re.sub(r"\s*\.\s*", ".", body)
    chain = rf"(?<![\w.]){receiver}\.(\w+)\.{name}\s*\("
    fields = re.findall(chain, body)
    if len(fields) != 1 or re.search(
        rf"\b{receiver}\.{fields[0]}\b(?:\s*,\s*[\w.]+)*\s*=(?!=)", body
    ):
        return ""
    statement = rf"\breturn\s+{chain}\s*{first[1] or ''}\s*\)\s*}}$"
    return fields[0] if re.search(statement, body) else ""


def _assigned(prose: str, package: str, owner: str, peer: str, field: str) -> bool:
    """Accept a struct literal field or an explicit assignment in the setup."""
    if not all(name.isidentifier() for name in (package, owner, peer, field)) or re.search(
        r"\b(?:instead|replace[sd]?|without|except|rather|not|ignore[sd]?)\b", prose, re.I
    ):
        return False
    prose = prose.replace("`", "")
    setup = re.split(r"(?<=[.!])\s+", prose, maxsplit=1)[0]
    prefix = rf"(?<![\w.])(?:{re.escape(package)}\.)?"
    first = list(re.finditer(rf"{prefix}{owner}\b", setup))
    second = list(re.finditer(rf"{prefix}{peer}\b", setup))
    if len(first) != 1 or len(second) != 1 or first[0].end() > second[0].start():
        return False
    between = setup[first[0].end() : second[0].start()]
    tail = setup[second[0].end() :]
    if len(re.findall(rf"\b{field}\b", setup)) != 1:
        return False
    # A later assignment can replace the configured delegate before the call.
    if re.search(
        rf"\b{field}\s*(?:[:=](?!=)|is set to\b)|\bas\s+{field}\b|"
        rf"\b(?:set|change|assign)\s+(?:\w+\.)?{field}\b",
        prose[len(setup) :],
        re.I,
    ):
        return False
    # A nested struct can own a different field with the same name.
    value = r"(?:\s*\{[^{}]*})?"
    if re.fullmatch(rf"\s*\{{(?:[^{{}}]*,)?\s*{field}\s*:\s*&?\s*", between):
        return bool(re.match(value + r"\s*[,}]", tail))
    # Prose can describe a nested owner too. Accept only simple sibling
    # assignments before the field whose implementation we want.
    prefix_match = re.match(r"\s+with\s+", between)
    if not prefix_match:
        return False
    parts = re.split(r",\s*|\s+and\s+", between[prefix_match.end() :])
    if any(not re.fullmatch(r"[A-Z]\w*\s*[:=]\s*[\w.]+", p.strip()) for p in parts[:-1]):
        return False
    last = parts[-1].strip()
    if re.fullmatch(rf"{field}\s*[:=]\s*&?", last):
        return bool(re.match(value + r"\s*(?:[,.!]|$)", tail))
    if not re.fullmatch(r"(?:an?\b\s*)?(?:(?:fresh|new)\b\s*)?&?", last):
        return False
    return bool(re.match(value + rf"\s+as\s+{field}\b", tail))


def _composed(ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit]) -> GoPath | None:
    """An explicit user-supplied implementation can complete an interface call."""
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or any(u.kind != "class_skeleton" or u.via != "both" for u in ranked[:2])
        or ranked[1].symbol.count("::") != 1
        or any(u.namespace for u in duplicates)
    ):
        return None
    first, second = ranked[:2]
    # A test can supply the example without asking for test source.
    request = re.sub(r"^(?:I'm|I am|We're|We are) testing\b", "I use", query)
    question = _question(request)
    if not question:
        return None
    prose, subject = question
    calls = re.findall(r"(?<![\w.])([A-Z]\w*)\s*\(([^()]*)\)", prose)
    if len(calls) != 1 or prose.count("(") != 1:
        return None
    name, value = calls[0]
    if "," in value:
        return None
    units = _members(first, ranked, duplicates)
    root = units.get(f"{first.symbol}::{name}")
    other = units.get(f"{second.symbol}::{name}")
    if (
        not root
        or not other
        or root.via != "both"
        or other.via != "both"
        or first.symbol not in units
        or second.symbol not in units
        or first.symbol == second.symbol
        or not (field := _forwarded_field(root, other, name, bool(value.strip())))
        or not (declared := _field(units, first.symbol, field, embedded=False))
    ):
        return None
    package, owner = package_selector(first)
    peer = package_selector(second)[1]
    if not _assigned(prose, package, owner, peer, field) or not re.fullmatch(
        rf"type\s+{re.escape(peer)}\s+struct\s*{{[^{{}}]*}}", _clean(_lines(second))
    ):
        return None
    if declared != second.symbol and declared in units:
        if not re.search(r"\binterface\s*{", _clean(_lines(units[declared]))):
            return None
    if (
        root.path == other.path
        and root.start_line <= other.end_line
        and other.start_line <= root.end_line
    ):
        return None
    a, b = ranked.index(root), ranked.index(other)
    if not 2 <= a < _FIRST_PAGE <= b < _POOL_KEEP:
        return None
    return GoPath((a, b), a + 1, query, subject)


def select_go_path(
    ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit]
) -> GoPath | None:
    first = ranked[0]
    owner = first.symbol if first.kind == "class_skeleton" else first.symbol.rpartition("::")[0]
    if (
        first.kind not in {"function", "class_skeleton"}
        or owner.count("::") != 1
        or not go_source(first.path)
    ):
        return None
    if composed := _composed(ranked, query, duplicates):
        return composed
    if not (question := _question(query)):
        return None
    prose, subject = question
    selectors = _selectors(first, owner, prose)
    if not selectors:
        return None
    candidates = [f"{owner}::{p[1]}" for p in selectors]
    # The written receiver carries no package path. Check the whole
    # candidate pool before restricting the call to the leading package.
    for u in (*ranked, *duplicates):
        package, member = package_selector(u)
        typ, _, method = member.partition("::")
        # The same spelling can name a package function or an instance
        # method. Apply the same receiver rule to both competing types.
        if (
            (
                (package, member) in selectors
                or (typ, method) in selectors
                or (typ.lower(), method) in selectors
            )
            and u.symbol not in candidates
            and go_source(u.path)
        ):
            return None
    units = _members(first, ranked, duplicates)
    if any(s not in units for s in candidates):
        return None
    symbols = [u.symbol for u in ranked]
    root = units[candidates[0]]
    if not (decl := _declaration(root)):
        return None
    other: CodeUnit | None
    if len(candidates) == 2:
        other = units[candidates[1]]
        if first.symbol not in candidates:
            return None
        fixed = 1
        query = _pair_query(query, selectors[0][0])
        subject = _pair_query(subject, selectors[0][0])
        # A namesake on a different receiver can keep its rank without
        # claiming this qualified call's share of the source budget.
        for obj, name in selectors:
            subject = re.sub(rf"(?<![\w.]){obj}\.{name}(?=\()", "it", subject)
    else:
        i = symbols.index(root.symbol)
        if (
            not 0 < i < _FIRST_PAGE
            or root.via != "both"
            or not (other := _private(units, root, decl))
        ):
            return None
        fixed = min(i + 1, 3) if first.kind == "class_skeleton" else min(i, 2)
    if not _declaration(other) or (
        root.path == other.path
        and root.start_line <= other.end_line
        and other.start_line <= root.end_line
    ):
        return None
    pair = (symbols.index(root.symbol), symbols.index(other.symbol))
    return GoPath(pair, fixed, query, subject) if max(pair) < _POOL_KEEP else None
