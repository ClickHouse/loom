"""Group overloaded Java calls on one declared receiver and one shared argument."""

from __future__ import annotations

import re

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.java_companions import _same_outline, restore_overloads
from server.code.app.search.java_context import _LOCAL, _Method, _method, _production
from server.code.app.search.java_documentation import _LINK, _TYPE_ARGS, _variable_type
from server.code.app.search.java_members import _INERT, _LITERAL, _request
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.units import CodeUnit

_SITE = re.compile(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*) *\( *([a-z]\w*) *\)")


def _outlines(pool: list[CodeUnit], kind: str) -> list[tuple[str, CodeUnit]]:
    package = pool[0].path.rpartition("/")[0]
    found = []
    for u in pool:
        if u.kind != "class_skeleton" or u.path.rsplit("/", 1)[-1] != f"{kind}.java":
            continue
        if (
            u.path.rpartition("/")[0] != package
            or len(u.body) > MAX_BODY_CHARS
            or u.elided
            or u.granularity != "unit"
            or u.symbol != f"{module_scope(u.path)}::{kind}"
        ):
            return []
        header = u.body.removeprefix(continuation_prefix("//")).partition("\n")[0]
        if not re.match(
            rf"(?:(?:public|sealed|abstract|final) )*(?:class|interface) {kind}\b", header
        ):
            return []
        found.append((header, u))
    return found


def _accepted(pool: list[CodeUnit], kind: str) -> set[str]:
    # A sealed type can name a direct subtype even when the subtype has no hits.
    types = {kind}
    for header, _ in _outlines(pool, kind):
        if "sealed " in header:
            types.update(re.findall(r"\bpermits +([A-Z]\w*)\b(?!\s*[.$])", header))
    return types


def _implementation(
    pool: list[CodeUnit], name: str, *, helper: bool = False
) -> tuple[_Method, str, str] | None:
    # A convenience overload can turn a string key into the object accepted
    # by the implementation. If present it must call the same local method.
    root = pool[0]
    symbol = f"{root.symbol}.{name}"
    hits = [i for i, u in enumerate(pool) if u.path == root.path and unnumbered(u.symbol) == symbol]
    if not 1 <= len(hits) <= 2 or not _FIRST_PAGE <= hits[0] < _POOL_KEEP:
        return None
    methods = []
    targets = []
    forwarded = ""
    visibility = ("public ", "private ") if helper else ("public ",)
    for i in hits:
        m = _method(i, pool[i])
        if not m or not m.declaration.startswith(visibility) or "static" in m.declaration.split():
            return None
        param = re.search(
            rf"\b{name} *\( *(?:final )?([A-Z]\w*(?:<[\w?]+>)?) (\w+) *\)", m.declaration
        )
        if not param:
            return None
        methods.append(m)
        if param[1] == "String":
            local = [c for c in _LOCAL.finditer(m.body) if c[1] == name]
            if len(local) != 1 or not re.fullmatch(r"[a-z]\w*", arg := local[0][2].strip()):
                return None
            before = m.body[: local[0].start()].rstrip()
            binding = re.search(
                rf"(?:^|[;{{}}]) *(?:final )?([A-Z]\w*)(?:<[\w?]+>)? {arg} *=(?!=)", before
            )
            if before.endswith((".", ">")) or not binding:
                return None
            forwarded = binding[1]
        else:
            # A concrete type argument can reject the value even if its raw type agrees.
            generic = re.search(r"<(\w+)>", param[1])
            if generic and not re.match(
                rf"(?:public|private) (?:final )?<{generic[1]}> ", m.declaration
            ):
                return None
            targets.append((m, param[1], param[2]))
    if len(targets) != 1 or (
        forwarded and forwarded not in _accepted(pool, targets[0][1].partition("<")[0])
    ):
        return None
    outlines = [
        u
        for u in pool
        if u.path == root.path
        and u.symbol == root.symbol
        and u.kind == "class_skeleton"
        and u.start_line <= pool[hits[0]].start_line <= u.end_line
    ]
    if len(outlines) != 1 or not _same_outline(pool, methods, declared=outlines[0]):
        return None
    return targets[0]


def _linked_type(pool: list[CodeUnit], kind: str, terminal: str) -> str:
    references = {
        owner
        for _, u in _outlines(pool, kind)
        for doc in _INERT.finditer(u.body)
        if doc[0].startswith("/**")
        for owner, method in _LINK.findall(doc[0])
        if owner and method == terminal
    }
    if len(references) != 1:
        return ""
    owner = references.pop()
    accepted = _accepted(pool, kind)
    candidates = _outlines(pool, owner)
    for header, _ in candidates:
        base = re.search(
            rf"\bclass {owner}{_TYPE_ARGS} (?:extends|implements) ([A-Z]\w*)\b(?!\s*[.$])", header
        )
        if owner not in accepted and (not base or base[1] not in accepted):
            return ""
    return owner if candidates else ""


def _fluent_argument(pool: list[CodeUnit], text: str, arg: str, kind: str) -> bool:
    # A var binding alone cannot rule out String. Require the argument
    # type's own Javadoc to link the terminal operation and a declaration
    # returning its owner. A name match in a different package is ambiguous.
    binding = re.search(
        rf"\bvar {arg} *= *[a-z]\w*(?:\.[a-z]\w* *\([^(){{}};]*\)){{0,3}}"
        r"\.([a-z]\w*) *\(([^(){};]*)\)\.([a-z]\w*) *\(([^(){};]*)\) *(?=;|\.(?: |$)|$)",
        text,
    )
    if not binding or len(re.findall(rf"\b{arg} *=(?!=)", text)) != 1:
        return False
    # A line break after a dot can look like a sentence boundary.
    if re.match(r"\.\s*(?:<|[\w$]+\s*[.(;\[])", text[binding.end() :]):
        return False
    producer, before, terminal, after = binding.groups()
    arguments = {producer: before, terminal: after}
    package = pool[0].path.rpartition("/")[0]
    if not (owner := _linked_type(pool, kind, terminal)):
        return False
    # Both links of the chain must return the documented owner. Reject a
    # conflicting overload, even when the class outline is its only hit.
    calls = re.compile(rf"\b({producer}|{terminal})\s*\(")
    declared: dict[str, str] = {}
    matched: set[str] = set()
    for u in pool:
        if u.kind not in {"function", "class_skeleton"} or not u.path.endswith(".java"):
            continue
        if len(u.body) > MAX_BODY_CHARS:
            return False
        if (terminal not in u.body and producer not in u.body) or not _production(u.path):
            continue
        # Whitespace, comments and type annotations can separate the
        # package qualifier from the simple name of the return type.
        code = re.sub(r"\.\s+", ".", _INERT.sub(" ", u.body))
        for call in calls.finditer(code):
            name = call[1]
            if (
                u.elided
                or u.granularity != "unit"
                or r"\u" in code
                or u.path.rpartition("/")[0] != package
                or (name == terminal and u.path.rsplit("/", 1)[-1] != f"{owner}.java")
                or declared.setdefault(name, u.path) != u.path
                or ".@" in code
                or not re.search(rf"(?<![\w$.]){owner}{_TYPE_ARGS}\s+$", code[: call.start()])
            ):
                return False
            params, close, _ = code[call.end() :].partition(")")
            if not close or "(" in params:
                return False
            arity = params.count(",") + 1 if params.strip() else 0
            args = arguments[name]
            count = args.count(",") + 1 if args.strip() else 0
            if arity == count or ("..." in params and count >= arity - 1):
                matched.add(name)
    return len(matched) == 2


def select_java_arguments(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[list[CodeUnit], tuple[int, ...]] | None:
    """Prefer the common implementations when a caller passes the same object."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    root = ranked[0]
    if (
        not duplicates
        or len(ranked) < _POOL_KEEP
        or len(ranked) + len(duplicates) > 3 * _POOL
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not _production(root.path)
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
    ):
        return None
    text = _LITERAL.sub("#", re.sub(r"(?<=\w)'(?=\w)", "’", query)).replace("`", "")
    request = _request(text)
    sites = _SITE.findall(request)
    if (
        not 1 <= len(sites) <= 2
        or len(sites) != request.count("(")
        or any("(" not in part for part in request.split("?") if part.strip())
        or len({(r, a) for r, _, a in sites}) != 1
        or any(token in text for token in ("::", "->", "/*", "//", r"\u"))
    ):
        return None
    receiver, _, arg = sites[0]
    owner = root.symbol.rpartition("::")[2]
    if receiver == arg or not re.fullmatch(r"[A-Z]\w*", owner):
        return None
    declared = re.search(
        rf"(?<![\w$.])(?<!\. ){owner}{_TYPE_ARGS} (?:(?:named|called) )?{receiver}\b( *=(?!=))?",
        text,
    )
    if (
        not declared
        or _variable_type(text, receiver) != owner
        or len(re.findall(rf"\b{receiver} *=(?!=)", text)) != bool(declared[1])
        or re.search(rf"\. *{receiver} *\.", text)
        or len(re.findall(rf"\b{receiver} *\. *\w+ *\(", text)) != len(sites)
        or len(re.findall(rf"(?<![\w$.-]){arg}\b", text)) != len(sites) + 1
        or any(u.namespace for u in duplicates)
    ):
        return None
    pool = ranked + duplicates
    if len({u.unit_id for u in pool}) != len(pool):
        return None
    methods: list[_Method] = []
    forwarded: set[tuple[str, str]] = set()
    kinds = set()
    for name in dict.fromkeys(name for _, name, _ in sites):
        if not (match := _implementation(pool, name)):
            return None
        target, param, variable = match
        methods.append(target)
        kinds.add(param.partition("<")[0])
        for call in _LOCAL.finditer(target.body):
            if call[2].strip() != variable or call[1] == name:
                continue
            if target.body[: call.start()].rstrip().endswith((".", ">")) or re.search(
                rf"\b{variable} *=(?!=)", target.body
            ):
                continue
            forwarded.add((call[1], param))
    if (
        len(kinds) != 1
        or len(forwarded) > _MAX_NAMES
        or (
            root.via != "both" and not any(pool[m.index].via in ("both", "vector") for m in methods)
        )
    ):
        return None
    kind = kinds.pop()
    if len({u.path for u in pool if u.path.rsplit("/", 1)[-1] == f"{kind}.java"}) > 1:
        return None
    if not (
        re.search(rf"(?<![\w$.])(?<!\. ){kind}{_TYPE_ARGS} {arg}\b", text)
        and _variable_type(text, arg, implied=kind) == kind
    ) and not _fluent_argument(pool, text, arg, kind):
        return None
    helpers = [
        helper[0]
        for name, param in forwarded
        if (helper := _implementation(pool, name, helper=True)) and helper[1] == param
    ]
    if len(helpers) > 1 or len(helpers) + len(methods) < 2:
        return None
    methods.extend(helpers)
    ids = tuple(pool[m.index].unit_id for m in methods)
    if len(set(ids)) != len(ids) or not group_subject(query, ranked[:_FIRST_PAGE], ids):
        return None
    return restore_overloads(ranked, pool, methods, {m.name for m in methods})
