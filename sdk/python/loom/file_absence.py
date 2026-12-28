"""Match a Go default to its absence check and the value that leaves the method."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_intent import location_request
from loom.file_options import _body, _child, _items, _parser, _text, go_package
from loom.file_selection import _ordered_anchors

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_MISSING = re.compile(
    r"(?:What|Which|what|which) check in (\w+) "
    r"(?:(returns|uses|chooses|selects|makes) (?:the )?(default|fallback)(?: value)?"
    r"(?: apply)?) only (?:when|if|for) (?:the |an? )?([a-z]+)(?: is)? (?:absent|missing|unset)"
)
_ALTERNATIVES = re.compile(
    r"where (?:does|will) (?:the )?([a-z]+) (?:use|check|inspect) (?:the )?([a-z]+) to "
    r"(?:(?:choose|pick|decide) between |decide whether to (?:use |treat (?:the )?([a-z]+) as ))"
    r"([a-z]+) (?:and|or) ([a-z]+)"
)
_IDENT = r"[A-Za-z]\w*"


def _key(*values: str) -> bytes:
    return sha256("\0".join(values).encode()).digest()


def absence_request(catalog: FileCatalog, query: str) -> bytes | None:
    if len(query) > 256 or not go_package(catalog):
        return None
    question = re.sub(
        r"\b(what|which) (?:branch|condition) in ", r"\1 check in ", query, flags=re.I
    )
    if not (loc := location_request(question)):
        return None
    if check := _MISSING.fullmatch(loc.action):
        rows = catalog._matches(check[1])
        if len(rows) != 1 or _ordered_anchors(query) != (check[1],) or not _parser():
            return None
        context = ""
        if loc.report:
            report = re.fullmatch(
                r"(?:i|we) (?:stored|put|saved) nil (?:under|at|for) "
                r"(?:a |the )?(?:([a-z]+) )?([a-z]+)",
                loc.report.lower(),
            )
            if not report or report[2] != check[4]:
                return None
            context = report[1] or ""
        return _key(check[1], check[3], check[4], context)
    choice = _ALTERNATIVES.fullmatch(loc.action.lower())
    if not choice or choice[4] == choice[5] or _ordered_anchors(query):
        return None
    empty = re.fullmatch(
        r"(?:the |an? )?(?:incoming )?([a-z]+) (?:has no|lacks) ([a-z]+)", loc.report.lower()
    )
    if not empty or not _parser():
        return None
    return _key(
        empty[1], empty[2], choice[1], choice[2], choice[3] or "", *sorted((choice[4], choice[5]))
    )


def _presence(
    name: str, receiver: str, params: dict[str, str], read: Node, check: Node, final: Node
) -> tuple[bytes, ...]:
    outputs = re.fullmatch(rf"({_IDENT}),\s*({_IDENT})", _child(read, "left"))
    index = re.fullmatch(rf"{receiver}\.({_IDENT})\[({_IDENT})\]", _child(read, "right"))
    if not outputs or not index or index[2] not in params or len(params) != 2:
        return ()
    value, present = outputs.groups()
    fallback = next(n for n in params if n != index[2])
    role = re.fullmatch(r"(default|fallback)(?:[A-Z]\w*)?", fallback)
    branch = _body(check, "consequence")
    if (
        len({value, present, receiver, *params}) != 5
        or not role
        or _child(check, "condition") != "!" + present
        or len(branch) != 1
        or _text(branch[0]) != "return " + fallback
        or _text(final) != "return " + value
    ):
        return ()
    return tuple(
        _key(name, role[1], index[2].lower(), context) for context in ("", index[1].lower())
    )


def _alternative(if_node: Node, side: str, local: str) -> str:
    steps = _body(if_node, side)
    if len(steps) != 1 or steps[0].type != "assignment_statement":
        return ""
    literal = re.fullmatch(rf'{local}\s*=\s*"([A-Za-z]+)"', _text(steps[0]))
    return literal[1].lower() if literal else ""


def _empty(
    owner: str, receiver: str, params: dict[str, str], read: Node, check: Node, final: Node
) -> tuple[bytes, ...]:
    local = _child(read, "left")
    access = re.fullmatch(rf"({_IDENT})(?:\.({_IDENT}))?\.({_IDENT})", _child(read, "right"))
    branch = _body(check, "consequence")
    if (
        not access
        or access[1] not in params
        or not re.fullmatch(_IDENT, local)
        or local in params
        or local == receiver
        or local.lower() != access[3].lower()
        or _child(check, "condition") != f'{local} == ""'
        or len(branch) != 1
        or branch[0].type != "if_statement"
        or branch[0].child_by_field_name("initializer")
        or not re.fullmatch(rf"return {_IDENT}\({receiver},\s*{local}\)", _text(final))
    ):
        return ()
    condition = re.fullmatch(rf"{access[1]}\.({_IDENT}) == nil", _child(branch[0], "condition"))
    choices = sorted(
        _alternative(branch[0], side, local) for side in ("consequence", "alternative")
    )
    if not condition or not choices[0] or choices[0] == choices[1]:
        return ()
    subject = params[access[1]].lstrip("*").rsplit(".", 1)[-1].lower()
    container = (access[2] or subject).lower()
    if not owner.lower().startswith(local.lower()):
        return ()
    role = owner[len(local) :].lower()
    evidence = condition[1].lower()
    signals = [evidence]
    if params[access[1]] == "*http.Request" and condition[1] == "TLS":
        signals.append("connection")
    return tuple(
        _key(container, local.lower(), role, s, object_name, *choices)
        for s in signals
        for object_name in ("", subject)
    )


def absent_keys(fn: Node) -> tuple[bytes, ...]:
    """Both forms read once, check that result and return a value derived from it."""
    if fn.type != "method_declaration" or fn.descendant_count > 256:
        return ()
    steps = _body(fn)
    if [s.type for s in steps] != ["short_var_declaration", "if_statement", "return_statement"]:
        return ()
    read, check, final = steps
    if check.child_by_field_name("initializer") or check.child_by_field_name("alternative"):
        return ()
    binding = re.fullmatch(rf"\(({_IDENT}) \*?({_IDENT})\)", _child(fn, "receiver"))
    if not binding:
        return ()
    receiver, owner = binding.groups()
    params = {}
    for p in _items(fn.child_by_field_name("parameters")):
        for arg in p.children_by_field_name("name"):
            params[_text(arg)] = _child(p, "type")
    if "nil" in params or receiver == "nil":
        return ()
    if "," in _child(read, "left"):
        return _presence(_child(fn, "name"), receiver, params, read, check, final)
    return _empty(owner, receiver, params, read, check, final)
