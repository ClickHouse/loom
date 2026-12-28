"""Find a conversion and a separate operation on its named result class."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_intent import _COMMAND, _REPORT_REQUEST, _SEPARATOR, class_roles, sentences
from loom.file_options import _child, _items, _text
from loom.file_scoped_pairs import (
    OTHER_CLASS_TARGET,
    directories_agree,
    indexed_class,
    indexed_method,
    restricted_location,
)
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations, _root

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_scoped_pairs import Method

    _Target = tuple[_Declaration, bytes]

_INPUT = r"(?:an?|the) (?:already )?([a-z]+ed) (?:value|object|condition|expression|input|result)"
_OUTPUT = r"(?:an?|the) ([a-z]+(?: [a-z]+)?)"
_PASSIVE = re.compile(rf"is {_INPUT} (?:turned|converted|transformed) into {_OUTPUT}")
_ACTIVE = re.compile(rf"(?:build|create|construct|make)s? {_OUTPUT} from {_INPUT}")
_UPDATE = re.compile(
    r"(?:sets?|appl(?:y|ies)|updates?) (?:the )?([a-z]+) ([a-z]+) "
    r"when ([a-z]+ing) (?:an?|the) ([a-z]+(?: [a-z]+)?)"
)
_CACHE = re.compile(r"caches? (?:its|the) (?:printable form|string representation|text)")


def _key(*parts: str) -> bytes:
    return sha256("\0".join(parts).encode()).digest()


def _update(node: Node, first: str, mode: str, method: str) -> bytes | None:
    """An update must write to the value produced by the named factory."""
    previous = node.prev_named_sibling
    write = re.match(r"(\w+) [|+]= ", first)
    if not write or not previous or previous.end_byte - previous.start_byte > 512:
        return None
    items = _items(previous)
    if len(items) != 1 or items[0].type != "assignment" or _child(items[0], "left") != write[1]:
        return None
    call = items[0].child_by_field_name("right")
    if not call or call.type != "call":
        return None
    if _child(call, "function") == "cast":
        args = _items(call.child_by_field_name("arguments"))
        if len(args) != 2 or args[1].type != "call":
            return None
        call = args[1]
    factory = re.fullmatch(r"([a-z]+)_([a-z]+)", _child(call, "function"))
    if not factory or write[1].split("_")[-1] != factory[2]:
        return None
    return _key("write", _root(method), factory[2], _root(factory[1]), mode)


def guarded(node: Node, method: str) -> bytes | None:
    """Keep each write with its own condition. A bare class name cannot show a conversion."""
    if node.end_byte - node.start_byte > 4096:
        return None
    block = node.parent
    if not block or not block.parent or block.parent.type != "function_definition":
        return None
    test = _child(node, "condition")
    steps = _items(node.child_by_field_name("consequence"))
    if not steps:
        return None
    first = _text(steps[0])
    if source := re.fullmatch(r"([a-z]+)\.([a-z_]+) is not None", test):
        value, field = source.groups()
        target = "".join(word.capitalize() for word in field.split("_"))
        assignment = f"self.{field} = {target}"
        if first == f"{assignment}({value}.{field})":
            return _key("create", value, target)
        # Explicit allocation bypasses the constructor. Require the checked
        # input to initialize the resulting instance in the same branch.
        if (
            first == f"{assignment}.__new__({target})"
            and len(steps) > 1
            and re.fullmatch(
                rf"self\.{field}\.\w+ = (?:{value}\.{field}|\w+\({value}\.{field}\))",
                _text(steps[1]),
            )
        ):
            return _key("create", value, target)
    if mode := re.fullmatch(r"""\w+ == (['"])([a-z_]+)\1""", test):
        return _update(node, first, mode[2], method)
    if method == "__str__" and (slot := re.fullmatch(r"self\.(\w+) is None", test)):
        field = "self." + slot[1]
        returned = node.next_named_sibling
        if (
            len(steps) == 1
            and not node.child_by_field_name("alternative")
            and re.fullmatch(rf"self\.{slot[1]} = \w+\(.+\)", first)
            and returned
            and returned.end_byte - returned.start_byte < 256
            and _text(returned) == "return " + field
        ):
            return _key("cache")
    return None


def request(catalog: FileCatalog, query: str) -> tuple[_Target, _Target] | None:
    if (
        len(query) > 256
        or (" into " not in query and " from " not in query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _EXCLUSION.search(query)
    ):
        return None
    text = re.sub(r"^[Ww]hich files should I (?:read|check) to see ", "", query)
    if intro := re.match(r"^[Ff]or (?:an?|the) ([a-z]+(?: [a-z]+)?), ", text):
        if restricted_location(intro[1]) or any(
            p.search(intro[1]) for p in (_COMMAND, _REPORT_REQUEST, _SEPARATOR, OTHER_CLASS_TARGET)
        ):
            return None
        text = text[intro.end() :]
    text = re.sub(r"^[Ww]here in ", "Where ", text)
    text = re.sub(r"\? I (?:also )?(?:need|want) the ", "? Show the ", text)
    parts = sentences(text)
    if len(parts) == 2 and not parts[0].asked:
        return None
    roles = class_roles(text)
    if not roles or OTHER_CLASS_TARGET.search(text):
        return None
    left, right = roles
    if passive := _PASSIVE.fullmatch(left.action):
        value, target = passive.groups()
    elif active := _ACTIVE.fullmatch(left.action):
        target, value = active.groups()
    else:
        return None
    if target.removesuffix(" object").replace(" ", "") != right.name.lower():
        return None
    if _CACHE.fullmatch(right.action):
        operation = "__str__"
        action = _key("cache")
    elif update := _UPDATE.fullmatch(right.action):
        obj, detail, verb, mode = update.groups()
        operation = _root(verb)
        action = _key("write", operation, obj, _root(detail), mode.replace(" ", "_"))
    else:
        return None
    a, b = (indexed_class(catalog, role.name) for role in roles)
    if not a or not b or a.path == b.path or not _locations(query, (a.path, b.path)):
        return None
    if not directories_agree(catalog, query, a.path, b.path):
        return None
    if not any(indexed_method(a, label, rows) for label, rows in catalog._owners.items()):
        return None
    if not any(
        _root(label) == operation and indexed_method(b, label, rows)
        for label, rows in catalog._owners.items()
    ):
        return None
    return (a, _key("create", value, right.name)), (b, action)


def paths(catalog: FileCatalog, query: str, methods: tuple[Method, ...]) -> tuple[str, ...]:
    pair = request(catalog, query)
    if not pair:
        return ()
    for cls, key in pair:
        matches = sum(
            key in m.inputs and m.declaration.qualified.rpartition("::")[0] == cls.qualified
            for m in methods
        )
        if matches != 1:
            return ()
    return tuple(cls.path for cls, _ in pair)
