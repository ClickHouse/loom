"""Rank a Go method on a package function's declared result."""

from __future__ import annotations

import re
from collections.abc import Sequence

from server.code.app.search.go_evidence import _QUOTED, _declaration, go_source, package_selector
from server.code.app.search.go_method_path import _members, receiver_body
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE
from server.code.domain.units import CodeUnit

# A single named local result. A tuple, a container and a qualified
# return type do not name a receiver in this package.
_RESULT = re.compile(r"func (?:\(\w+ \*?\w+\) )?[A-Z]\w*\(([^()\n]*)\) \*?([^\W\d]\w*) \{")
_ARGS = r"\(([\w., ]*)\)"
_METHOD = re.compile(r"\.([A-Z]\w*)" + _ARGS)
_RETURN = re.compile(
    r"(?:return (?P<direct>\w+\.\w+)\([^(){}]*\)|"
    r"(\w+) := (?P<local>\w+\.\w+)\([^(){}]*\) return \2(?:\.\w+)?) \}$"
)


def _arity(arguments: str) -> int:
    return len(arguments.rstrip(" ,").split(",")) if arguments.strip() else 0


def _package_bound(text: str, package: str) -> bool:
    # A receiver or a multiple assignment can also bind the package name.
    package = re.escape(package)
    return bool(
        re.search(
            rf"\bfunc\b|\b(?:var|const|type)\s+(?:\w+\s*,\s*)*{package}\b|"
            rf"\b{package}\b(?:\s*,\s*\w+)*\s*:?=(?!=)",
            text,
        )
    )


def _operation(text: str, start: int, end: int) -> tuple[str, int, int, int] | None:
    """Return the next selector and the span of the resulting expression."""
    method = _METHOD.match(text, end)
    if method is None:
        # Bind only a simple short declaration. Reject another write, a
        # shadow, an address escape or a different occurrence of the name.
        before, after = text[:start], text[end:]
        assign = re.search(r"(?<![\w.])([^\W\d]\w*)\s*:=\s*$", before)
        if (
            not assign
            or assign[1] == "_"
            or before[: assign.start()].rstrip().endswith(",")
            or not re.match(r"(?:$|[ ,;?]|[.](?!\w))", after)
            or re.match(r" +[.+*/%&|\[(-]", after)
        ):
            return None
        target = assign[1]
        if re.search(rf"\b{target}\b(?!\.\w)", after):
            return None
        uses = list(re.finditer(rf"(?<![\w.]){target}(?=\.[A-Z]\w*\()", after))
        if len(uses) != 1 or not (method := _METHOD.match(text, end + uses[0].end())):
            return None
        start = end + uses[0].start()
    return method[1], _arity(method[2]), start, method.end()


def _helper(units: dict[str, CodeUnit], step: CodeUnit, decl: tuple[str, str]) -> CodeUnit | None:
    # Follow one private delegate only when its result reaches the return.
    if not (receiver := receiver_body(decl)) or not (m := _RETURN.search(receiver[1])):
        return None
    obj, _, name = (m["direct"] or m["local"]).partition(".")
    if obj != receiver[0] or not name[0].islower():
        return None
    target = units.get(f"{step.symbol.rpartition('::')[0]}::{name}")
    return target if target and target is not step and _declaration(target) else None


def _steps(
    units: dict[str, CodeUnit],
    text: str,
    factory: re.Match[str],
    source: CodeUnit,
    owner: str,
) -> list[CodeUnit]:
    start, end = factory.span()
    package = source.symbol.partition("::")[0]
    chosen: list[CodeUnit] = []
    helper = None
    # Leave space for the first hit, the resolved producer and one delegate.
    for _ in range(2):
        if not (call := _operation(text, start, end)):
            break
        name, arity, start, end = call
        target = units.get(f"{package}::{owner}::{name}")
        if not target or target in chosen or not (method := _declaration(target)):
            break
        if _arity(method[1].split("(", 2)[2].partition(")")[0]) != arity:
            break
        chosen.append(target)
        helper = _helper(units, target, method)
        if not (result := _RESULT.match(method[1])):
            break
        owner = result[2]
    if helper and helper not in chosen:
        chosen.append(helper)
    return chosen


def select_go_result(
    ranked: list[CodeUnit],
    query: str,
    duplicates: Sequence[CodeUnit],
    definition: str,
) -> tuple[int, ...]:
    """Use the resolved package call to disambiguate a method, even after file diversity."""
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search.function_question import asks_for_behavior_source, asks_for_wrapper

    if len(query) > MAX_BODY_CHARS or not query.endswith("?") or "." not in query:
        return ()
    source = next((u for u in ranked[:_FIRST_PAGE] if u.unit_id == definition), None)
    if not source or not go_source(source.path) or source.symbol.count("::") != 1:
        return ()
    selector = ".".join(package_selector(source))
    if (
        selector + "(" not in query
        or not (decl := _declaration(source))
        or not (head := _RESULT.match(decl[1]))
    ):
        return ()
    text = _QUOTED.sub("_", query).replace("`", "")
    package, _, producer = selector.partition(".")
    if (
        any(c in text for c in ('"', "//", "/*", "~~~"))
        or re.search(r"\bimport\b", text)
        or _package_bound(text, package)
    ):
        return ()
    calls = list(re.finditer(rf"(?<![\w.]){re.escape(selector)}{_ARGS}", text))
    if len(calls) != 1 or _arity(calls[0][1]) != _arity(head[1]):
        return ()
    # An argument name or the condition on an input file can look like
    # a documentation or location lookup. Keep requests for callers intact.
    prose = text[: calls[0].start(1)] + text[calls[0].end(1) :]
    prose = re.sub(
        r"\b(returns? (?:for|on) (?:an? )?(?:non-?empty|empty|missing|invalid) )"
        r"(?:files?|paths?)\b",
        r"\1input",
        prose,
        flags=re.I,
    )
    # Keep an explicit subject such as "the function wrapping Open".
    # The shared wrapper check treats "the function" alone as a pronoun.
    subject = re.sub(r"\b(?:the|that|this) (method|function)\b", r"\1", prose, flags=re.I)
    if (
        not asks_for_behavior_source(prose)
        or asks_for_named_callers(prose, producer)
        or asks_for_wrapper(subject, producer)
    ):
        return ()
    units = _members(source, ranked, duplicates)
    if units.get(source.symbol) is not source:
        return ()
    return tuple(ranked.index(u) for u in _steps(units, text, calls[0], source, head[2]))
