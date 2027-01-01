"""Keep a Go method and the helpers it calls beside the type that led the search."""

from __future__ import annotations

import re
from collections import defaultdict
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

# Only the physical lines of one declaration count. Raw strings can span lines.
_INERT = re.compile(r"""//[^\n]*|/\*(?s:.*?)\*/|`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""")
_DECL = re.compile(
    r"func (?:\(([^\W\d]\w*) \*?([^\W\d]\w*)\) )?([^\W\d]\w*)\([^(){}\n]*\)[^{}\n]*\{"
)
_CALL = re.compile(r"(?<![\w.])(?:(\w+)\.)?(\w+)\(")
_RANGE = re.compile(r"\bfor _, (\w+) := range (\w+)\.(\w+) \{\s*if [(! ]*(?=\1\.)")


def _subject(query: str) -> tuple[str, str] | None:
    # The question helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers, called_names
    from server.code.app.search.function_question import _LOCATION, _LOOKUP, _asks_for_its_callers

    if "?" not in query or "```" in query or "~~~" in query or not asks_for_implementation(query):
        return None
    # Neither a selector nor a lookup word inside a quoted argument is a request.
    query = re.sub(r""""(?:\\.|[^"\\])*"|(?<!\w)'[^']*'(?!\w)""", " ", query)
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


def _code(unit: CodeUnit) -> str:
    if (
        unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or len(unit.body) > MAX_BODY_CHARS
    ):
        return ""
    lines = retained_source_lines(
        dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    code = _INERT.sub(" ", "".join(lines or ())).strip()
    if re.search(r"""["'`]|/\*|\*/""", code):
        return ""
    return code


def _declaration(unit: CodeUnit) -> tuple[str, str] | None:
    if unit.kind != "function":
        return None
    code = _code(unit)
    head = _DECL.match(code)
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


def _range_sites(ranked: list[CodeUnit], root: CodeUnit, body: str, receiver: str) -> set[int]:
    """A guard on a ranged value needs a slice of the same receiver type."""
    loops = [m for m in _RANGE.finditer(body) if m[2] == receiver]
    if not loops:
        return set()
    owner = root.symbol.rpartition("::")[0]
    shapes = [u for u in ranked if u.symbol == owner and u.kind == "class_skeleton"]
    if len(shapes) != 1 or (shape := shapes[0]).path != root.path or shape.elided:
        return set()
    # A large struct can continue in an overlapping source chunk.
    chunks = [
        u
        for u in ranked
        if u.path == root.path
        and (u is shape or u.kind == "other")
        and u.start_line <= shape.end_line
        and u.end_line >= shape.start_line
    ]
    if len(chunks) > 4:
        return set()
    field = re.compile(rf"(?m)^[ \t]*(\w+) \[\]\*?{re.escape(bare_name(owner))}[ \t]*$")
    fields = {name for u in chunks for name in field.findall(_code(u).partition("\n}")[0])}
    return {m.end() for m in loops if m[3] in fields}


def select_go(ranked: list[CodeUnit], query: str) -> tuple[int, ...]:
    """Return original indices in call order, leaving the pool and its scores intact."""
    if not ranked or len(ranked) > 3 * _POOL or len(query) > MAX_BODY_CHARS:
        return ()
    first = ranked[0]
    if (
        not first.path.endswith(".go")
        or _noise_path(first.path, prose=True)
        or is_generated_file(first.path)
        or is_ci_or_docs_path(first.path)
        or is_vendored(first.path)
        or not (subject := _subject(" ".join(query.split())))
    ):
        return ()
    instance, name = subject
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
    sites = _range_sites(ranked, root, body, receiver)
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
