"""Keep a Go method and the helpers it calls beside the type that led the search."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from itertools import islice

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _POOL
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_QUOTED = re.compile(r""""(?:\\.|[^"\\])*"|(?<!\w)'[^']*'(?!\w)""")

# Only the physical lines of one declaration count. Raw strings can span lines.
_INERT = re.compile(r"""//[^\n]*|/\*(?s:.*?)\*/|`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")
_HEAD = r"func (?:\(([^\W\d]\w*) \*?([^\W\d]\w*)\) )?([^\W\d]\w*)"
_DECL = re.compile(_HEAD + r"\([^(){}\n]*\)[^{}\n]*\{")
_VISITOR = re.compile(_HEAD + r"\(\w+ func\(\*?\w+\)\) \{")
_CALL = re.compile(r"(?<![\w.])(?:(\w+)\.)?(\w+)\(")
_RANGE = re.compile(r"\bfor _, (\w+) := range (\w+)\.(\w+) \{\s*if [(! ]*(?=\1\.)")


def _subject(query: str) -> tuple[str, str] | None:
    # The question helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers, called_names
    from server.code.app.search.function_question import _LOCATION, _LOOKUP, _asks_for_its_callers

    if "?" not in query or "```" in query or "~~~" in query or not asks_for_implementation(query):
        return None
    # Neither a selector nor a lookup word inside a quoted argument is a request.
    query = _QUOTED.sub(" ", query)
    names, _ = spelled_names(query, _MAX_NAMES + 1)
    selectors = [p for p in names if len(p) > 1]
    if len(names) > _MAX_NAMES or len(selectors) != 1 or len(selectors[0]) != 2:
        return None
    receiver, name = selectors[0]
    selector = re.escape(f"{receiver}.{name}")
    # An instance can be named in prose without parentheses. A bare mention
    # of a selector (for example, a field assignment) is not a call.
    if not name[0].isupper() or not re.search(
        rf"(?<![\w.]){selector}\(|\b(?:I|we) (?:call|invoke) {selector}\b", query
    ):
        return None
    prose = re.sub(rf"\b{selector}\b", "it", query)
    if (
        query.count("(") != query.count(")")
        or called_names(prose) - {"it"}
        or re.search(r"\b(?:definitions?|usage|examples?)\b", prose, re.I)
        or _LOOKUP.search(prose)
        or _LOCATION.search(prose)
        or _asks_for_its_callers(prose)
        or asks_for_named_callers(query, name)
        or not (
            asks_about_behavior(prose) or re.search(r"\bwhat [^?]{1,96}\breturns?\b", prose, re.I)
        )
    ):
        return None
    return receiver, name


def _lines(unit: CodeUnit) -> list[str]:
    if (
        unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or len(unit.body) > MAX_BODY_CHARS
    ):
        return []
    lines = (
        retained_source_lines(
            dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
        )
        or []
    )
    return [line.rstrip("\r\n") + "\n" for line in lines]


def _clean(lines: list[str]) -> str:
    code = _INERT.sub(" ", "".join(lines)).strip()
    if re.search(r"""["'`]|/\*|\*/""", code):
        return ""
    return code


def _declaration(unit: CodeUnit, *, visitor: bool = False) -> tuple[str, str] | None:
    if unit.kind != "function":
        return None
    code = _clean(_lines(unit))
    head = (_VISITOR if visitor else _DECL).match(code)
    if not head or not code.endswith("}"):
        return None
    receiver, owner, name = head.groups("")
    if unit.symbol.split("::")[1:] != ([owner, name] if owner else [name]):
        return None
    # Reject a truncated span or another declaration after this body.
    stack = []
    for token in re.finditer(r"[(){}\[\]]", code[:-1]):
        char = token[0]
        if char in "({[":
            stack.append(char)
        elif not stack or stack.pop() != {")": "(", "]": "[", "}": "{"}[char]:
            return None
        elif not stack and token.start() >= head.end():
            return None
    if stack != ["{"]:
        return None
    return receiver, code


def _shape_source(shape: CodeUnit, ranked: list[CodeUnit], hidden: Sequence[CodeUnit]) -> str:
    # A large struct can rank by its middle piece. Start at the declared
    # line, even if an overlapping chunk contains an earlier struct.
    parts = [shape, *(u for u in hidden if u.path == shape.path and u.symbol == shape.symbol)]
    if len(parts) > 4:
        return ""
    parts.sort(key=lambda u: u.start_line)
    start = parts[0].start_line
    lines: list[str] = []
    for part in parts:
        if (
            part.kind != "class_skeleton"
            or part.start_line != start + len(lines)
            or not (piece := _lines(part))
        ):
            return ""
        lines.extend(piece)
    end = parts[-1].end_line
    tails = [
        u
        for u in ranked
        if u.path == shape.path and u.kind == "other" and u.start_line <= end < u.end_line
    ]
    if len(tails) == 1 and (tail := _lines(tails[0])):
        # Only extend a source fragment along an identical overlap.
        count = end - tails[0].start_line + 1
        overlap = min(count, len(lines))
        if lines[-overlap:] == tail[count - overlap : count]:
            lines.extend(tail[count:])
    return _clean(lines)


def _slice_fields(code: str, owner: str) -> set[str]:
    if not (head := re.match(rf"type\s+{re.escape(owner)}\s+struct\s*{{", code)):
        return set()
    field = re.compile(rf"\s*(\w+) \[\]\*?{re.escape(owner)}\s*")
    fields = set()
    depth = 1
    for line in code[head.end() :].splitlines():
        if depth == 1 and (match := field.fullmatch(line)):
            fields.add(match[1])
        for brace in re.finditer("[{}]", line):
            depth += 1 if brace[0] == "{" else -1
            if not depth:
                return fields
    return set()


def _range_sites(
    ranked: list[CodeUnit], root: CodeUnit, body: str, receiver: str, hidden: Sequence[CodeUnit]
) -> set[int]:
    """A guard on a ranged value needs a slice of the same receiver type."""
    loops = [m for m in _RANGE.finditer(body) if m[2] == receiver]
    if not loops:
        return set()
    owner = root.symbol.rpartition("::")[0]
    shapes = [u for u in ranked if u.symbol == owner and u.kind == "class_skeleton"]
    if len(shapes) != 1 or (shape := shapes[0]).path != root.path or shape.elided:
        return set()
    fields = _slice_fields(_shape_source(shape, ranked, hidden), bare_name(owner))
    return {m.end() for m in loops if m[3] in fields}


def go_source(path: str, *, resolved_wrapper: bool = False) -> bool:
    return (
        path.endswith(".go")
        and not _noise_path(path, prose=True)
        and (resolved_wrapper or not is_generated_file(path))
        and not is_ci_or_docs_path(path)
        and not is_vendored(path)
    )


def package_selector(unit: CodeUnit) -> tuple[str, str]:
    package, _, member = unnumbered(unit.symbol).partition("::")
    return bare_name(package), member


def select_go(
    ranked: list[CodeUnit], query: str, hidden: Sequence[CodeUnit] = ()
) -> tuple[int, ...]:
    """Return original indices in call order, leaving the pool and its scores intact."""
    if not ranked or len(ranked) > 3 * _POOL or len(query) > MAX_BODY_CHARS:
        return ()
    first = ranked[0]
    if not go_source(first.path) or not (subject := _subject(" ".join(query.split()))):
        return ()
    instance, name = subject
    # File saturation can hide a package function behind the method
    # of a type whose name also fits the receiver.
    if any(package_selector(u) == subject and go_source(u.path) for u in hidden):
        return ()
    by_name: dict[str, list[int]] = defaultdict(list)
    for i, unit in enumerate(ranked):
        if unit.path.endswith(".go") and unit.symbol:
            by_name[bare_name(unnumbered(unit.symbol))].append(i)
    if len(by_name[name]) != 1:
        return ()
    index = by_name[name][0]
    root = ranked[index]
    owner, _, leaf = root.symbol.rpartition("::")
    package = owner.partition("::")[0]
    typ = bare_name(owner)
    if (
        leaf != name
        or owner.count("::") != 1
        or instance == bare_name(package)
        or (instance[0].isupper() and instance != typ)
        or root.path != first.path
        or (index and (first.kind != "class_skeleton" or first.symbol != owner))
        or not (decl := _declaration(root))
    ):
        return ()
    receiver, code = decl
    body = code.partition("{")[2]
    # A nested parameter can repeat the receiver with the same written type.
    # A group can instead infer its type from an assignment on the last name.
    if receiver in {"", "_"} or re.search(
        rf"\b{receiver}(?:\s*,\s*\w+)*(?:\s*:?=(?!=)|[ \t]+(?!\*?{typ}\b(?!\.))[\w*\[<])", body
    ):
        return ()
    sites = _range_sites(ranked, root, body, receiver, hidden)
    chosen = [index]
    for call in islice(_CALL.finditer(body), 12):
        obj, helper = call.groups("")
        if (
            len(by_name[helper]) != 1
            or (obj and obj != receiver and call.start() not in sites)
            or body[: call.start()].rstrip().endswith(".")
        ):
            continue
        j = by_name[helper][0]
        unit = ranked[j]
        scope = owner if obj else package
        if (
            j in chosen
            or unit.path != root.path
            or unit.symbol != f"{scope}::{helper}"
            or (unit.start_line <= root.end_line and unit.end_line >= root.start_line)
            # A bare name in the signature or a binding can hide a package function.
            or (not obj and re.search(rf"\b{helper}\b(?!\()", code))
            or not _declaration(unit)
        ):
            continue
        chosen.append(j)
        if len(chosen) == 4:
            break
    return tuple(chosen) if index or len(chosen) > 1 else ()
