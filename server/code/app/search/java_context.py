"""Find Java methods that cover a behavior question on a page of outlines."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain

from server.code.app.search.java_members import _LITERAL, _POLAR, _request
from server.code.app.search.java_wrapper import _assignment_types, _source
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.units import CodeUnit

_MEMBER = re.compile(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*)\b")
_CONSTANT = re.compile(r"\b[A-Z]\w*\.[A-Z][A-Z0-9_]+\b")
_SETTER = re.compile(r"\bset([A-Z]\w*)\s*\(")
_OWNER = re.compile(r"([A-Z]\w*)\.([a-z]\w*)\Z")
_LOCAL = re.compile(r"(?<![\w$.])(?:this\.)?([a-z]\w*) *\(([^(){}]*)\)")


@dataclass(frozen=True)
class _Method:
    index: int
    owner: str
    name: str
    declaration: str
    body: str


def _production(path: str) -> bool:
    return (
        path.endswith(".java")
        and not _noise_path(path, prose=True)
        and not is_ci_or_docs_path(path)
        and not is_generated_file(path)
        and not is_vendored(path)
    )


def _method(i: int, u: CodeUnit) -> _Method | None:
    if u.kind != "function" or not _production(u.path):
        return None
    scope, _, short = u.symbol.rpartition("::")
    match = _OWNER.fullmatch(short)
    if (
        not match
        or scope != module_scope(u.path)
        or u.path.rsplit("/", 1)[-1] != match[1] + ".java"
    ):
        return None
    source = _source(u, match[2])
    if not source:
        return None
    declaration, _, body = source.partition("{")
    # An unqualified call inside another class can name a different method.
    if re.search(r"\b(?:class|interface|enum|record)\s+\w+|\bnew\s+[^;{}]+\)\s*{", body):
        return None
    # Whitespace or a removed comment after a dot cannot turn a qualified
    # invocation into a call on the current receiver.
    return _Method(i, match[1], match[2], declaration, re.sub(r" *\. *", ".", body))


def _receiver(receiver: str, owner: str) -> bool:
    # A lower-case receiver can match the last word of a class name.
    return len(receiver) >= 3 and owner.endswith(receiver[0].upper() + receiver[1:])


def matches_receiver(text: str, receiver: str, owner: str) -> bool:
    """A declared receiver type takes precedence over a matching name suffix."""
    if not _receiver(receiver, owner):
        return False
    declared = _assignment_types(text, "", receiver, receiver)
    possible = {name for name in re.findall(r"\b[A-Z]\w*\b", text) if _receiver(receiver, name)}
    # In "Does reader.read()" the word before the call is not a type declaration.
    declarations = re.sub(rf"\b{receiver}(?= *\. *[a-z]\w* *\()", "", text.replace("`", ""))
    possible.update(
        name
        for name in re.findall(rf"\b([A-Z]\w*) +{receiver}\b", declarations)
        if not name.isupper()
    )
    possible.update(re.findall(rf"\b{receiver} *= *new +(?:\w+\.)*([A-Z]\w*)\b", text))
    return not (
        declared is None
        or declared - {owner}
        or possible - {owner}
        or re.search(rf"\b(?!{owner}\b)[A-Z]\w*(?:<[^<>]*>)? +{receiver}\b *[=):]", text)
    )


def _argument(kind: str, value: str) -> bool:
    """Check simple literals. A variable's runtime type is unknown."""
    kind = kind.removeprefix("java.lang.")
    if value == '""':
        return kind in {"String", "CharSequence", "Object"}
    if value in {"true", "false"}:
        return kind in {"boolean", "Boolean", "Object"}
    if value == "null":
        return kind not in {"boolean", "byte", "char", "short", "int", "long", "float", "double"}
    if re.fullmatch(r"[+-]?\d+", value):
        return kind in {"int", "long", "float", "double", "Integer", "Number", "Object"}
    return bool(re.fullmatch(r"[a-zA-Z_]\w*(?:\.\w+)*", value))


def _compatible(method: _Method, args: str) -> bool:
    declaration = re.search(rf"\b{method.name} *\(([^()]*)\)", method.declaration)
    if not declaration:
        return False
    params = declaration[1].strip().split(",")
    values = args.strip().split(",")
    if len(params) != len(values):
        return False
    if params == [""]:
        return values == [""]
    for param, value in zip(params, values, strict=True):
        match = re.fullmatch(r"(?:final )?([\w.]+) \w+", param.strip())
        if not match or not _argument(match[1], value.strip()):
            return False
    return True


def _accepts(method: _Method, text: str, receiver: str) -> bool:
    """Check simple invocations even if a different overload never made the pool."""
    target = rf"\b{receiver}\.{method.name}" if receiver else rf"(?<![\w$.]){method.name}"
    calls = list(re.finditer(target + r"\b\s*\(", text))
    if not calls:
        # A request can name a method in prose without giving its arguments.
        return bool(re.search(rf"\b(?:call|invoke) +{target}\b", text))
    for call in calls:
        args, close, _ = text[call.end() :].partition(")")
        if not close or not _compatible(method, args):
            return False
    return True


def _configuration(
    methods: list[_Method], constants: set[str], properties: set[str]
) -> tuple[int, ...]:
    """Require both the named settings and the constant in one connected group."""
    reads = {prefix + key: key for prefix in ("get", "is") for key in properties}
    selected: list[_Method] = []
    covered: set[str] = set()
    for method in methods:
        used = constants.intersection(_CONSTANT.findall(method.body))
        used.update(
            reads[name] for name in re.findall(r"\b(\w+) *\( *\)", method.body) if name in reads
        )
        if used:
            selected.append(method)
            covered.update(used)
    if covered != constants | properties or not 2 <= len(selected) <= 3:
        return ()
    if len({m.owner for m in selected}) != 1:
        return ()
    # Each method must participate in a local call. With at most three
    # nodes this excludes both isolated readers and disconnected pairs.
    targets = {m.name: m for m in selected}
    connected: set[str] = set()
    for method in selected:
        for name, args in _LOCAL.findall(method.body):
            if name in targets and name != method.name:
                if not _compatible(targets[name], args):
                    return ()
                connected.update((name, method.name))
    return tuple(m.index for m in selected) if connected == targets.keys() else ()


def _calls(
    ranked: list[CodeUnit],
    methods: list[_Method],
    text: str,
    members: set[tuple[str, str]],
    constants: set[str],
) -> tuple[int, ...]:
    paths = {u.path for u in ranked[:_FIRST_PAGE] if u.kind == "class_skeleton"}
    direct: list[_Method] = []
    calls = re.findall(r"(?<![\w$.])([a-z]\w*) *\(", text)
    if members and (calls or not re.search(r"\b[a-z]\w*\.[a-z]\w* *\(", text)):
        return ()
    bindings: dict[str, str] = {}
    for receiver, name in sorted(members):
        hits = [m for m in methods if m.name == name and _receiver(receiver, m.owner)]
        if len(hits) != 1 or ranked[hits[0].index].path not in paths:
            return ()
        hit = hits[0]
        if (
            bindings.setdefault(receiver, hit.owner) != hit.owner
            or not matches_receiver(text, receiver, hit.owner)
            or not _accepts(hit, text, receiver)
        ):
            return ()
        direct.extend(hits)
    if not members:
        # A bare invocation can identify a method on the named lead type.
        owner = ranked[0].symbol.rpartition("::")[2]
        named = set(re.findall(r"\b[A-Z]\w*\b", text))
        # Leave comparisons to the selector that keeps both implementations.
        owners = {u.symbol.rpartition("::")[2] for u in ranked if u.kind == "class_skeleton"}
        owners.update(m.owner for m in methods if m.name in calls)
        if named & owners != {owner}:
            return ()
        if len(calls) != 1:
            return ()
        direct = [m for m in methods if m.owner == owner and m.name == calls[0]]
        if (
            len(direct) != 1
            or ranked[direct[0].index].path != ranked[0].path
            or not _accepts(direct[0], text, "")
        ):
            return ()
    if not direct or any(ranked[m.index].via != "both" for m in direct):
        return ()
    direct.sort(key=lambda m: m.index)
    if constants:
        owners = {m.owner for m in direct}
        related = [
            m
            for m in methods
            if m.owner in owners
            and constants.issubset(_CONSTANT.findall(m.body))
            and ranked[m.index].via == "both"
        ]
        if len(related) != 1:
            return ()
        if related[0] not in direct:
            direct.extend(related)
    elif len(direct) == 1:
        # Repeated calls to a local helper can determine several branches
        # of the requested behavior. A peer method on another object cannot.
        root = direct[0]
        helpers = [
            m
            for m in methods
            if m != root
            and m.owner == root.owner
            and "private" in m.declaration.split()
            and re.search(rf"\b{re.escape(m.name)} *\( *\)", m.declaration)
            and len(re.findall(rf"(?<![\w$.])(?:this\.)?{re.escape(m.name)} *\( *\)", root.body))
            > 1
        ]
        if len(helpers) != 1:
            return ()
        direct.extend(helpers)
    return tuple(m.index for m in direct)


def _disjoint(
    method: _Method, alternate: CodeUnit, query: str, members: set[tuple[str, str]]
) -> bool:
    """A String literal cannot select a one-argument primitive overload."""
    other = _method(-1, alternate)
    if not other or not re.search(
        rf"\b{method.name} *\( *(?:final )?String \w+ *\)", method.declaration
    ):
        return False
    if not re.search(
        rf"\b{method.name} *\( *(?:final )?"
        r"(?:int|byte|long|short|char|boolean|float|double) \w+ *\)",
        other.declaration,
    ):
        return False
    occurrences = re.findall(rf"\.{method.name}\b", query)
    return len(occurrences) == 1 and any(
        name == method.name
        and re.search(rf'\b{receiver}\.{name} *\( *"(?:\\.|[^"\\])*" *\)', query)
        for receiver, name in members
    )


def select_java_context(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[int, ...]:
    """Score existing hits only. Receiver words are ranking signals, never resolved edges."""
    from server.code.app.search.function_question import group_subject

    page = ranked[:_FIRST_PAGE]
    if (
        len(page) < _FIRST_PAGE
        or page[0].kind != "class_skeleton"
        or not _production(page[0].path)
        or sum(u.kind == "class_skeleton" for u in page) < 2
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not asks_for_implementation(query)
    ):
        return ()
    text = _LITERAL.sub(lambda m: m[0][0] * 2, query)
    if (
        not _request(text)
        or not (asks_about_behavior(text) or _POLAR.search(text))
        # Leave parameterized receiver declarations to the explicit type selector.
        or any(token in text for token in ("::", "<", ">", "/*", "//", "~~~"))
        or re.search(r"\b[A-Z]\w* *\. *[a-z]|\bnew +\w+ *\(", text)
    ):
        return ()
    members = set(_MEMBER.findall(text))
    constants = set(_CONSTANT.findall(text))
    properties = set(_SETTER.findall(text))
    if not members and not constants and "(" not in text:
        return ()
    if len(members) > 3 or len(constants) > 3:
        return ()
    if properties and (
        members
        or not constants
        or set(re.findall(r"\b(\w+) *\(", text)) != {"set" + key for key in properties}
    ):
        return ()
    # A simple name cannot join methods from different packages.
    files: dict[str, set[str]] = defaultdict(set)
    for u in chain(ranked, duplicates):
        if u.path.endswith(".java"):
            files[u.path.rsplit("/", 1)[-1]].add(u.path)
    methods = [method for i, u in enumerate(ranked[:_POOL_KEEP]) if (method := _method(i, u))]
    if properties:
        if not re.search(rf"\b{re.escape(page[0].symbol.rpartition('::')[2])}\.[A-Z]", text):
            return ()
        selected = _configuration(
            [m for m in methods if ranked[m.index].via == "both"],
            constants,
            properties,
        )
    else:
        selected = _calls(ranked, methods, text, members, constants)
    if not 2 <= len(selected) <= 3 or len(set(selected)) != len(selected):
        return ()
    if sum(u.kind == "function" and i not in selected for i, u in enumerate(page)) > 1:
        return ()
    for candidate in methods:
        if candidate.index not in selected:
            continue
        u = ranked[candidate.index]
        if len(files[candidate.owner + ".java"]) != 1 or any(
            d.path == u.path
            and d.symbol == u.symbol
            and not _disjoint(candidate, d, query, members)
            for d in duplicates
        ):
            return ()
    ids = tuple(ranked[i].unit_id for i in selected)
    return selected if group_subject(query, page + [ranked[i] for i in selected], ids) else ()
