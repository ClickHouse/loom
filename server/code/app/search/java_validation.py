"""Rank the checks on a Java result and the concrete input rule selected by the caller."""

from __future__ import annotations

import re
from collections import Counter

from server.code.app.search.java_context import (
    _Method,
    _method,
    _production,
)
from server.code.app.search.java_dispatch import INDIRECT, dispatch, routes_for
from server.code.app.search.java_documentation import (
    FURTHER_ACCESS,
    OBJECT_CALLS,
    complete_chains,
    same_object,
)
from server.code.app.search.java_members import _LITERAL
from server.code.app.search.java_overloads import _quote
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.call_guards import _balanced_outer
from server.code.domain.units import CodeUnit

_CALL = re.compile(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*) *\(([^()]*)\)")
_FAILURE = re.compile(r"\b(?:throws?|thrown|exceptions?|errors?|fails?|failures?)\b", re.I)
_THROWS = re.compile(r"\bif *\(([^;{}]+)\) *\{? *throw new [A-Z]\w* *\(")


def _reads(condition: str, name: str) -> bool:
    # A call with the same name does not read the local variable.
    return bool(re.search(rf"(?<![\w.]){name}\b(?! *\()", condition))


def _rejects(guard: _Method, returned: str) -> bool:
    """The rejection must depend on the argument, directly or through a local value."""
    signature = re.fullmatch(
        rf"private void {guard.name} *\( *(?:final )?{returned} (\w+) *\) *", guard.declaration
    )
    thrown = _THROWS.search(guard.body)
    if not signature or not thrown or INDIRECT.search(guard.body):
        return False
    prefix = guard.body[: thrown.start()]
    arg = signature[1]
    if "{" in prefix or re.search(rf"\b{arg} *=(?!=)", prefix):
        return False
    values = {arg}
    for statement in prefix.split(";"):
        local = re.fullmatch(rf" *[\w<>?,. ]+ (\w+) *= *(?:this\.)?\w+\( *{arg} *\) *", statement)
        if local and len(re.findall(rf"\b{local[1]} *=(?!=)", prefix)) == 1:
            values.add(local[1])
    return any(_reads(thrown[1], name) for name in values)


def _check(action: _Method, returned: str, peers: list[_Method]) -> tuple[str, _Method] | None:
    """A check on a different object cannot establish what happens before this return."""
    body = action.body
    last = re.search(r"\breturn ([a-z]\w*) *; *}$", body)
    if not last or len(re.findall(r"\breturn\b", body)) != 1 or "{" in body:
        return None
    result = last[1]
    allocation = re.search(rf"\b{returned} {result} *= *new +{returned} *\(", body)
    if (
        not allocation
        or re.search(rf"\b{result}\b", body[: allocation.start()])
        or len(re.findall(rf"\b{result} *=(?!=)", body)) != 1
        or INDIRECT.search(body)
    ):
        return None
    guards = [
        m
        for m in peers
        if re.search(rf"; *(?:this\.)?{m.name} *\( *{result} *\) *;", body[allocation.end() :])
        and _rejects(m, returned)
    ]
    return (result, guards[0]) if len(guards) == 1 else None


def _candidates(pool: list[CodeUnit], text: str, counts: Counter[str]) -> list[_Method]:
    """Only inspect calls from the question, explicit guards and final dispatchers."""
    directory = pool[0].path.rpartition("/")[0]
    names = set(re.findall(r"\.([a-z]\w*) *\(", text))
    methods = []
    for i, unit in enumerate(pool):
        if unit.kind != "function" or unit.path.rpartition("/")[0] != directory:
            continue
        if (
            unit.symbol.rpartition(".")[2] not in names
            and "throw" not in unit.body
            and "final" not in unit.body
            and "this" not in unit.body
        ):
            continue
        if method := _method(i, unit):
            # An overload can handle the same arguments without forwarding them.
            if "final void " in method.declaration and counts[unnumbered(unit.symbol)] != 1:
                continue
            methods.append(method)
    # Filtering a partial or unrecognized declaration cannot turn an
    # overloaded name into a unique one.
    seen = Counter(pool[m.index].symbol for m in methods)
    return [m for m in methods if counts[pool[m.index].symbol] == seen[pool[m.index].symbol]]


def _concrete(factory: _Method) -> tuple[str, str] | None:
    """Require the same new instance to be registered and returned."""
    match = re.fullmatch(
        r" *([A-Z]\w*(?:<[\w, ]+>)?) ([a-z]\w*) *= *new ([A-Z]\w*)(?:<[\w, ]*>)? *"
        r"(\([^;{}]*\)) *; *(?:this\.)?[a-z]\w*\.[a-z]\w* *\( *\2 *\) *; *return \2 *; *}",
        factory.body,
    )
    # A chained call after the constructor can return a different implementation.
    if (
        not match
        or not _balanced_outer(match[4])
        or not re.fullmatch(
            rf"public (?:final )?{re.escape(match[1])} {factory.name} *\( *\) *",
            factory.declaration,
        )
    ):
        return None
    return match[1], match[3]


def _builder(methods: list[_Method], owner: str, name: str) -> str:
    # Only another fixed arity can rule out a sibling before overload selection.
    options = []
    for m in methods:
        if m.owner != owner or m.name != name:
            continue
        signature = re.fullmatch(
            rf"(?:@Override )?public (?:final )?([A-Z]\w*) {name} *\( *(?:final )?"
            r"(?:java\.lang\.)?String \w+((?: *, *(?:final )?[\w.]+ \w+)*) *\) *",
            m.declaration,
        )
        if not signature or "..." in signature[2]:
            return ""
        if not signature[2]:
            options.append(signature[1])
    return options[0] if len(options) == 1 else ""


def _configured(
    text: str,
    action: _Method,
    returned: str,
    result: str,
    methods: list[_Method],
    pool: list[CodeUnit],
) -> tuple[int, ...]:
    # A factory can return a base type. Follow its allocation only to
    # a concrete override taking both the caller and the result type.
    if not complete_chains(text):
        return ()
    choices = []
    for call in _CALL.finditer(text):
        if call[2] == action.name:
            break
        next_call = re.match(r"\.([a-z]\w*) *\( *\)", text[call.end() :])
        if not next_call or not re.fullmatch(r' *"" *', call[3]):
            continue
        if not (builder := _builder(methods, action.owner, call[2])):
            continue
        for factory in methods:
            if (
                factory.owner == builder
                and factory.name == next_call[1]
                and (types := _concrete(factory))
            ):
                choices.append((factory, *types))
    if len(choices) != 1:
        return ()
    factory, base, owner = choices[0]
    if not (routes := routes_for(action, methods, pool, base, owner)):
        return ()
    failures = [
        m
        for m in methods
        if m.owner == owner
        and (
            signature := re.fullmatch(
                rf"@Override (?:protected|public) (?:final )?void {m.name} *\( *"
                rf"{action.owner} \w+ *, *(\w+) (\w+) *, *{returned} \w+ *\) *",
                m.declaration,
            )
        )
        and not INDIRECT.search(m.body)
        and (thrown := _THROWS.search(m.body))
        and _reads(thrown[1], signature[2])
        and not re.search(rf"\b{signature[2]} *=(?!=)", m.body[: thrown.end()])
        and dispatch(action, result, (action.owner, signature[1], returned), m.name, routes)
    ]
    if len(failures) != 1 or max(factory.index, failures[0].index) >= _POOL_KEEP:
        return ()
    return (factory.index, failures[0].index)


def select_java_validation(
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    named: dict[str, tuple[str, str] | None],
) -> tuple[int, ...]:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = ranked[:_FIRST_PAGE]
    root = page[0]
    if (
        len(page) < _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or len(ranked) + len(duplicates) > 3 * _POOL
        or not _production(root.path)
        or root.kind != "other"
        or any(u.kind == "function" for u in page)
        or any(u.namespace for u in duplicates)
        or not asks_for_behavior_source(query)
    ):
        return ()
    text = _LITERAL.sub(_quote, re.sub(r"(?<=\w)'(?=\w)", "’", query))
    request = " ".join(s for s in re.split(r"(?<=[.?!]) +", text) if s.endswith("?"))
    asked = _CALL.findall(request)
    if not asked or not _FAILURE.search(request) or len({a[:2] for a in asked}) != 1:
        return ()
    # A failure after the return can come from a different operation.
    if any(FURTHER_ACCESS.match(request, m.end()) for m in _CALL.finditer(request)):
        return ()
    receiver, name, _ = asked[0]
    owner = root.path.rsplit("/", 1)[-1].removesuffix(".java")
    target = named.get(name)
    if (
        not target
        or target[0] != root.path
        or not same_object(text, receiver, owner)
        or "=" in text
        or len(re.findall(rf"\b{name} *\(", text)) != len(asked)
        or any(obj != receiver for obj in OBJECT_CALLS.findall(text))
        or any(not re.fullmatch(r' *""(?: *, *"")* *', args) for _, _, args in asked)
    ):
        return ()
    pool = [*ranked, *duplicates]
    counts = Counter(unnumbered(u.symbol) for u in pool)
    methods = _candidates(pool, text, counts)
    peers = [m for m in methods if m.owner == owner]
    entries = [m for m in peers if m.name == name and pool[m.index].symbol == target[1]]
    if len(entries) != 1:
        return ()
    action = entries[0]
    signature = re.fullmatch(
        rf"public (?:final )?([A-Z]\w*) {name} *\( *String *\.\.\. \w+ *\) *",
        action.declaration,
    )
    if not signature or not (check := _check(action, signature[1], peers)):
        return ()
    result, guard = check
    if max(action.index, guard.index) >= min(_POOL_KEEP, len(ranked)):
        return ()
    extra = _configured(text, action, signature[1], result, methods, pool)
    if extra and max(extra) >= len(ranked):
        extra = ()
    selected = (action.index, guard.index, *extra)
    units = [ranked[i] for i in selected]
    ids = tuple(u.unit_id for u in units)
    if any(counts[u.symbol] != 1 for u in units) or not group_subject(query, page + units, ids):
        return ()
    return selected
