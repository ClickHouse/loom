"""Keep the private implementations of two Java calls with their public declarations."""

from __future__ import annotations

import re

from server.code.app.search.java_context import _LOCAL, _Method, _method, _production
from server.code.app.search.java_documentation import _accepts_calls
from server.code.app.search.java_members import (
    _INERT,
    _LITERAL,
    _outcome,
    _request,
    _unresolved_type,
)
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit


def _companion(pool: list[CodeUnit], public: _Method) -> _Method | None:
    # A local passed to a same-name overload has to match its declared type.
    # A direct return can also pass the result of a zero-argument accessor.
    calls = [m for m in _LOCAL.finditer(public.body) if m[1] == public.name]
    if calls:
        name, argument = public.name, calls[0][2].strip()
        before = public.body[: calls[0].start()].rstrip()
        # A receiver can be separated from the call by explicit type arguments.
        if (
            len(calls) != 1
            or before.endswith(".")
            or (before.endswith(">") and not before.endswith("->"))
            or not re.fullmatch(r"[a-z]\w*", argument)
        ):
            return None
    else:
        direct = re.fullmatch(
            r"return (?:this\.)?([a-z]\w*) *\( *((?:this\.)?[a-z]\w* *\( *\))? *\) *; *}",
            public.body.strip(),
        )
        if not direct or direct[1] == public.name:
            return None
        name, argument = direct[1], direct[2]
    root = pool[0]
    targets = [
        i
        for i, u in enumerate(pool)
        if i != public.index
        and u.path == root.path
        and unnumbered(u.symbol) == f"{root.symbol}.{name}"
    ]
    if len(targets) != 1:
        return None
    i = targets[0]
    if not (helper := _method(i, pool[i])) or "private" not in helper.declaration.split():
        return None
    parameter = re.search(
        rf"\b{name} *\( *(?:(?:final )?([\w.]+(?:<[\w.]+>)?) \w+ *)?\)", helper.declaration
    )
    if not parameter or bool(parameter[1]) != bool(argument):
        return None
    if calls and (
        not re.search(
            rf"(?<![\w$.]){re.escape(parameter[1])} {argument} *=(?!=)",
            public.body[: calls[0].start()],
        )
        or not _accepts_calls(helper, public.body, pool)
    ):
        return None
    return helper


def _same_outline(
    pool: list[CodeUnit], methods: list[_Method], *, declared: CodeUnit | None = None
) -> bool:
    # Separate declarations must be visible in the same outline. A second
    # chunk of one method cannot stand in for an overload.
    root = declared or pool[0]
    header = root.body.removeprefix(continuation_prefix("//")).partition("\n")[0]
    if declared is not None and (
        re.search(r"\b(?:extends|implements)\b", header)
        or (
            root is not pool[0]
            and (
                root.start_line != pool[0].end_line + 1
                or not root.body.startswith(continuation_prefix("//"))
            )
        )
    ):
        return False
    if not re.fullmatch(
        rf"(?:public )?(?:abstract |final )?class {methods[0].owner}\b[^{{}}]*{{ *", header
    ):
        return False
    spans = sorted((pool[m.index].start_line, pool[m.index].end_line) for m in methods)
    if not 0 < root.start_line < spans[0][0] <= spans[-1][1] <= root.end_line or any(
        left[1] >= right[0] for left, right in zip(spans, spans[1:], strict=False)
    ):
        return False
    ids = {pool[m.index].unit_id for m in methods}
    # A superclass can also supply the helper when an accessor's return
    # type is unknown. Check all four declarations for competing names.
    members = {m.name for m in methods}
    for u in pool:
        if not u.path.endswith(".java"):
            continue
        same = u.path == root.path
        if not same and u.path.rsplit("/", 1)[-1] == root.path.rsplit("/", 1)[-1]:
            return False
        # A receiver declared in the question rules out unrelated classes.
        if declared is not None and not same:
            continue
        if (
            u.kind == "function"
            and u.unit_id not in ids
            and bare_name(unnumbered(u.symbol)) in members
            and _production(u.path)
        ):
            return False
        if u.kind != "class_skeleton":
            continue
        if len(u.body) > MAX_BODY_CHARS:
            return False
        if u is not root and not any(name in u.body for name in members):
            continue
        if u.elided or u.granularity != "unit" or r"\u" in u.body or '"""' in u.body:
            return False
        code = " ".join(_INERT.sub(" ", u.body).split())
        if u is root:
            if re.search(r"""["']|/\*|\*/""", code):
                return False
            for m in methods:
                header = m.declaration.strip() + " {"
                if header not in code:
                    return False
                code = code.replace(header, "", 1)
        if any(re.search(rf"\b{name} *\(", code) for name in members):
            return False
    return True


def _one_owner(text: str, request: str, root: CodeUnit) -> bool:
    owner = bare_name(unnumbered(root.symbol))
    # Check the entire setup, even when a class is absent from the index.
    # A marked-up input can include a format label and capitalized data.
    # Only ignore a repeated word when locating it within that input.
    data: set[str] = set()

    def literal(match: re.Match[str]) -> str:
        data.update(re.findall(r"\b[A-Z]\w*\b", match[1]))
        return "input"

    prose = re.sub(r"(?:\b[A-Z]{2,} +)?`( *[<\[{][^\n`]*[>\]}] *)`", literal, text)
    if data:
        prose = re.sub(
            r"\b(before|after) ([A-Z]\w*)\b",
            lambda m: m[1] + " it" if m[2] in data else m[0],
            prose,
        )
    return not _unresolved_type(prose, {owner: root}) and all(
        name == owner for name in re.findall(r"\) +(?:on|of|from|for) +(\w+)", request)
    )


def select_java_companions(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit], reserved: tuple[int, ...]
) -> tuple[list[CodeUnit], tuple[int, ...]] | None:
    """Restore a distinct private overload suppressed by per-symbol diversity."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    root = ranked[0]
    if (
        not reserved
        or not duplicates
        or len(ranked) < _POOL_KEEP
        or len(ranked) + len(duplicates) > 3 * _POOL
        or root.kind != "class_skeleton"
        or not _production(root.path)
        or len(root.body) > MAX_BODY_CHARS
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
    ):
        return None
    # English contractions in the setup are not string delimiters.
    text = _LITERAL.sub("#", re.sub(r"(?<=\w)'(?=\w)", "’", query))
    request = _request(text)
    calls = set(re.findall(r"(?<![\w$.])([a-z]\w*) *\( *\)", request))
    if (
        len(calls) != 2
        or text.count("(") != 2
        or re.search(r"[.#>$] *\w+ *\(", text)
        or any("(" not in part for part in request.split("?") if part.strip())
        or not _outcome(request)
        or any(token in text for token in ("::", "->", "/*", "//", r"\u"))
    ):
        return None
    pool = ranked + duplicates
    if (
        any(u.namespace for u in duplicates)
        or len({u.unit_id for u in pool}) != len(pool)
        or not _one_owner(query, request, root)
    ):
        return None
    public = [
        m
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path == root.path
        and u.symbol.rpartition(".")[0] == root.symbol
        and u.symbol.rpartition(".")[2] in calls
        and (m := _method(i, u))
        and "public" in m.declaration.split()
        and _accepts_calls(m, text, pool)
    ]
    if (
        len(public) != 2
        or {m.name for m in public} != calls
        or not set(reserved).issubset(m.index for m in public)
    ):
        return None
    helpers = [h for m in public if (h := _companion(pool, m))]
    methods = public + helpers
    if (
        len(helpers) != 2
        or len({m.index for m in methods}) != len(methods)
        or not _same_outline(pool, methods)
        or not group_subject(
            query, ranked[:_FIRST_PAGE], tuple(pool[m.index].unit_id for m in methods)
        )
    ):
        return None

    return restore_overloads(ranked, pool, methods, calls, outline=True)


def restore_overloads(
    ranked: list[CodeUnit],
    pool: list[CodeUnit],
    methods: list[_Method],
    calls: set[str],
    *,
    outline: bool = False,
) -> tuple[list[CodeUnit], tuple[int, ...]] | None:
    # Only a confirmed overload shares a symbol slot. Keep every distinct
    # result and its rank, and let placement assign the new slot's score.
    trial = ranked.copy()
    selected = [0] if outline else []
    for method in methods:
        i = method.index
        if i >= len(ranked):
            if method.name not in calls:
                return None
            trial.append(pool[i].model_copy(update={"score": ranked[-1].score}))
            i = len(trial) - 1
        elif i >= _POOL_KEEP:
            return None
        selected.append(i)
    return (trial, tuple(selected)) if len(trial) > len(ranked) else None
