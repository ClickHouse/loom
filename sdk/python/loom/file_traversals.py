"""Recognize a Go traversal passing a stack into a nested value of its own type."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_selection import _WALK, _root

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog


_SIG = re.compile(r"func \((\w+) \*(\w+)\) (\w+)\(((?:\w+ \w+, )*)(\w+) \[\]\*(\w+)\) error \{")
_RANGE = re.compile(r"for _, (\w+) := range (\w+)\.\w+ \{")
_CHILD = re.compile(r"if (\w+), (\w+) := (\w+)(?:\.(\w+))?\.\(\*(\w+)\); (\w+) \{")


def _key(*words: str) -> bytes:
    return sha256(" ".join(_root(w) for w in words).encode()).digest()


def walk_request(query: str) -> bytes | None:
    if len(query) <= 256 and (m := _WALK.fullmatch(query)):
        return _key(*(w for w in m.groups()[1:] if w))
    return None


def _text(node: Node) -> str:
    return (node.text or b"").decode().strip()


def _statements(node: Node, field: str) -> list[Node]:
    block = node.child_by_field_name(field)
    if block and len(block.named_children) == 1:
        return block.named_children[0].named_children
    return []


def _returns_error(node: Node, err: str) -> bool:
    return " ".join(_text(node).split()) == f"if {err} != nil {{ return {err} }}"


def _visitor(steps: list[Node], sig: re.Match[str], entry: str) -> bool:
    if len(steps) not in (2, 3):
        return False
    owner, _, _, args, stack, _ = sig.groups()
    err, _, call = _text(steps[0]).partition(" := ")
    if not err.isidentifier() or not _returns_error(steps[-1], err):
        return False
    if len(steps) == 3:
        skip = re.fullmatch(
            rf"if {err} == (\w+) \{{ continue \}}", " ".join(_text(steps[1]).split())
        )
        if not skip or skip[1] in ("nil", err):
            return False
    return any(
        call == f"{fn}({entry}, {owner}, {stack})" for fn in re.findall(r"(\w+) \w+, ", args)
    )


def _descent(step: Node, sig: re.Match[str], entry: str, source: str) -> str | None:
    """Return the field used as a child, or the empty string for a direct child."""
    _, cls, name, args, stack, _ = sig.groups()
    branch = _CHILD.fullmatch(_text(step).partition("\n")[0])
    if (
        not branch
        or step.child_by_field_name("alternative")
        or branch[2] != branch[6]
        or branch[3] != source
        or branch[5] != cls
    ):
        return None
    parts = _statements(step, "consequence")
    if len(parts) != 4 or _text(parts[0]) != f"{stack} = append({stack}, {entry})":
        return None
    err, _, call = _text(parts[1]).partition(" := ")
    forwarded = ", ".join([*re.findall(r"(\w+) \w+, ", args), stack])
    if (
        not err.isidentifier()
        or call != f"{branch[1]}.{name}({forwarded})"
        or not _returns_error(parts[2], err)
        or _text(parts[3]) != f"{stack} = {stack}[:len({stack})-1]"
    ):
        return None
    return branch[4] or ""


def _walk(method: Node, sig: re.Match[str]) -> Iterator[tuple[bytes, bytes]]:
    owner, cls, _, _, stack, item = sig.groups()
    body = _statements(method, "body")
    if len(body) != 2 or body[0].type != "for_statement" or _text(body[1]) != "return nil":
        return
    loop = _RANGE.fullmatch(_text(body[0]).partition("\n")[0])
    if not loop or loop[2] != owner:
        return
    steps = _statements(body[0], "body")
    if not steps:
        return
    child = steps.pop()
    # A sibling loop must restore the same stack before this descent.
    if steps and steps[-1].type == "for_statement":
        sibling = steps.pop()
        nested = _RANGE.fullmatch(_text(sibling).partition("\n")[0])
        inner = _statements(sibling, "body")
        if (
            not nested
            or nested[2] != loop[1]
            or len(inner) != 1
            or _descent(inner[0], sig, loop[1], nested[1]) != ""
        ):
            return
    if steps and not _visitor(steps, sig, loop[1]):
        return
    if field := _descent(child, sig, loop[1], loop[1]):
        short = _key(stack, item)
        yield short, short
        yield _key(stack, item, cls, field), _key(stack, item, cls)


def _stacks(method: Node) -> Iterator[bytes]:
    """A different body or formatting cannot rule out a competing traversal."""
    params = method.child_by_field_name("parameters")
    if not params:
        return
    receiver = method.child_by_field_name("receiver")
    owner = ""
    if receiver and len(receiver.named_children) == 1:
        node = receiver.named_children[0].child_by_field_name("type")
        while node and node.type in ("pointer_type", "parenthesized_type") and node.named_children:
            node = node.named_children[-1]
        if node and node.type == "type_identifier" and node.end_byte - node.start_byte <= 256:
            owner = _text(node)
    for param in params.named_children:
        typ = param.child_by_field_name("type")
        if not typ or typ.type != "slice_type":
            continue
        elem = typ.child_by_field_name("element")
        if not elem or elem.type != "pointer_type":
            continue
        item = next((n for n in elem.named_children if n.type == "type_identifier"), None)
        # One item type can be shared by many parameter names. It must fit in a question.
        if item and item.end_byte - item.start_byte <= 256:
            label = _text(item)
            for name in param.children_by_field_name("name"):
                yield _key(_text(name), label)
                if owner:
                    yield _key(_text(name), label, owner)


def walks(catalog: FileCatalog, sources: Mapping[str, str]) -> dict[bytes, str]:
    """Check both ends of the slice change inside one indexed method."""
    files = {p: s for p, s in sources.items() if p.endswith(".go") and "[" in s and "*" in s}
    if (
        not any("append(" in s and "[:len(" in s for s in files.values())
        or sum(len(s.encode()) for s in files.values()) > 256 * 1024
    ):
        return {}
    try:
        import tree_sitter_go
        from tree_sitter import Language, Parser

        parser = Parser(Language(tree_sitter_go.language()))
    except (ImportError, TypeError, ValueError):
        return {}
    result: dict[bytes, tuple[str, bytes]] = {}
    stacks: dict[bytes, str] = {}
    for path, source in files.items():
        root = parser.parse(source.encode()).root_node
        if root.has_error:
            return {}
        for method in root.named_children:
            if method.type != "method_declaration":
                continue
            for key in _stacks(method):
                if stacks.setdefault(key, path) != path:
                    stacks[key] = ""
            if method.end_byte - method.start_byte > 8192:
                continue
            text = _text(method)
            if "[:len(" not in text or not (sig := _SIG.fullmatch(text.partition("\n")[0])):
                continue
            cls, name = sig[2], sig[3]
            owners = catalog._owners.get(cls, ())
            rows = [d for d in catalog._owners.get(name, ()) if d.path == path]
            if (
                len(owners) != 1
                or owners[0].kind != "struct"
                or len(rows) != 1
                or rows[0].qualified != owners[0].qualified + "::" + name
                or rows[0].kind != "function"
                or rows[0].tier != "treesitter"
                or (rows[0].start, rows[0].end)
                != (method.start_point.row + 1, method.end_point.row + 1)
            ):
                continue
            for key, scope in _walk(method, sig):
                result[key] = (path if key not in result else "", scope)
    # A named receiver can rule out a different type, but not a less familiar
    # traversal on the same type that takes the same stack.
    return {key: path if stacks.get(scope) == path else "" for key, (path, scope) in result.items()}
