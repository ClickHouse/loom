"""Locate two operations explicitly scoped to named Python classes."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_OPEN = re.compile(r"^(?i:(?:find|show|locate|identify|point) (?:me )?(?:to )?(?:both )?)")
_STEP = re.compile(
    r"(?i:(?:the|which|what) (?:part|code|method|branch) (?:of|in|inside|within) )"
    r"([A-Z][a-zA-Z]+) (?:that |which )?([a-z]+s) ([a-z]+(?:[ -][a-z]+)*?)"
    r"(?:(?: in (?:a|the) value)? like -?\d+(?:\.+\d+)*)?"
)
_OTHER = re.compile(
    r"\b(?:not|no|never|cannot|without|instead|except|excluding|unless|neither|nor|or|only|"
    r"also|else|another|caller|callee|reference|definition|trace|follow|plus|alongside|"
    r"where|who|why|which|what|how|then|rather|but|whose|that|it|they|as|if|"
    r"(?:along|together|[a-z]+ed) with|in|as well|followed|besides|"
    r"non(?:negative|positive|empty)?|nearly|almost|helpers?|handlers?|callbacks?|routines?|"
    r"while|when|after|by|against|via|to|since|because|once|including|for|"
    r"locations?|methods?|class(?:es)?|functions?|branch(?:es)?|files?|paths?|declarations?|"
    r"(?:part|code|logic|source|implementation) (?:that|for|of|in|which))\b"
)


_WIDTHS = "one two three four five six seven eight nine ten eleven twelve".split()


class Split(NamedTuple):
    first: _Words
    second: _Words
    width: int


class _Location(NamedTuple):
    name: str
    path: str
    verb: bytes
    words: _Words
    operands: Split | None


def indexed_class(catalog: FileCatalog, name: str) -> _Declaration | None:
    rows = catalog._owners.get(name, ())
    if len(rows) != 1:
        return None
    row = rows[0]
    if (
        row.kind != "class"
        or not row.path.endswith(".py")
        or not 0 < row.start < row.end
        or row.qualified != row.path[:-3].replace("/", ".") + "::" + name
    ):
        return None
    return row


def indexed_method(
    cls: _Declaration, label: str, rows: tuple[_Declaration, ...]
) -> _Declaration | None:
    if len(rows) > 128:
        return None
    target = cls.qualified + "::" + label
    methods = [d for d in rows if d.qualified == target]
    if len(methods) != 1:
        return None
    row = methods[0]
    if (
        row.path != cls.path
        or row.kind not in ("method", "function")
        or not cls.start < row.start <= row.end <= cls.end
    ):
        return None
    return row


def _operands(body: str, terms: _Terms) -> Split | None:
    parts = body.split(" from ")
    if len(parts) != 2 or " with " in body:
        return None
    # A width can describe only the prefix, never the remainder.
    width = 0
    if size := re.match(r"(?:(?:the|a|an) )?([a-z]+)-character ", parts[0]):
        if size[1] not in _WIDTHS:
            return None
        width = _WIDTHS.index(size[1]) + 1
        parts[0] = parts[0][size.end() :]
    a, b = (frozenset(terms(piece)) for piece in parts)
    return Split(a, b, width) if a - b and b - a else None


def _step(catalog: FileCatalog, step: str, terms: _Terms) -> _Location | None:
    part = _STEP.fullmatch(step)
    if not part or _OTHER.search(part[3]):
        return None
    name, verb, rest = part.groups()
    cls = indexed_class(catalog, name)
    if not cls:
        return None
    # An ordering modifier may refer back to an operand of this action.
    # It cannot introduce a different object or provide a missing term.
    body, _, order = rest.partition(" before ")
    operation = next(terms(verb), b"")
    words = frozenset(terms(body))
    # A subject cannot supply either object, or erase a modifier such as
    # "negative" just because the class name contains it.
    distinct = words.difference(terms(name), (operation,))
    if order:
        alternative = re.fullmatch(r"(?:trying|matching|checking|testing) [a-z]+er ([a-z]+)", order)
        if not alternative or not distinct.intersection(terms(alternative[1])):
            return None
    if not operation or len(distinct) < 2:
        return None
    operands = None
    if operation in terms("reject raise"):
        signs = words.intersection(terms("negative positive"))
        if " with " in body or len(signs) > 1 or (signs and len(words - signs) < 2):
            return None
    elif words.intersection(terms("empty negative positive")):
        return None
    if operation in terms("separate split unpack"):
        operands = _operands(body, terms)
        if not operands:
            return None
        words = operands.first | operands.second
    # The syntax pass can only confirm indexed direct methods.
    if not any(indexed_method(cls, label, rows) for label, rows in catalog._owners.items()):
        return None
    return _Location(name, cls.path, operation, words, operands)


def request(catalog: FileCatalog, query: str, terms: _Terms) -> tuple[_Location, _Location] | None:
    if (
        " and " not in query
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _EXCLUSION.search(query)
    ):
        return None
    parts = sentences(query)
    if len(parts) != 1:
        return None
    steps = re.split(r",? and ", _OPEN.sub("", parts[0].action, count=1))
    if len(steps) != 2:
        return None
    left, right = (_step(catalog, step, terms) for step in steps)
    if not left or not right or left.name == right.name:
        return None
    if not left.words - right.words or not right.words - left.words:
        return None
    if not _locations(query, tuple(dict.fromkeys((left.path, right.path)))):
        return None
    return left, right


class Rejection(NamedTuple):
    words: _Words
    modifiers: _Words


class Method(NamedTuple):
    declaration: _Declaration
    verbs: _Words
    identifiers: _Words
    splits: tuple[Split, ...]
    rejections: tuple[Rejection, ...]


def direct_method(catalog: FileCatalog, fn: Node, label: str, path: str) -> _Declaration | None:
    """Check both direct declarations, including their spans in this checkout."""
    block = fn.parent
    cls = block.parent if block and block.type == "block" else None
    if not cls or cls.type != "class_definition" or cls.has_error:
        return None
    if not cls.parent or cls.parent.type != "module" or cls.parent.has_error:
        return None
    name = cls.child_by_field_name("name")
    if not name or not name.text:
        return None
    subject = name.text.decode()
    row = indexed_class(catalog, subject)
    if (
        not row
        or row.path != path
        or row.start != cls.start_point.row + 1
        or row.end != cls.end_point.row + 1
    ):
        return None
    method = indexed_method(row, label, catalog._owners.get(label, ()))
    if not method or method.start != fn.start_point.row + 1 or method.end != fn.end_point.row + 1:
        return None
    return method


def _slice(value: Node) -> tuple[bytes, bytes] | None:
    """Look through a call on the result, as in text[2:].strip()."""
    if value.type == "call":
        fn = value.child_by_field_name("function")
        receiver = fn.child_by_field_name("object") if fn and fn.type == "attribute" else None
        if not receiver:
            return None
        value = receiver
    if value.type != "subscript" or value.named_child_count != 2:
        return None
    name = value.child_by_field_name("value")
    span = value.child_by_field_name("subscript")
    if not name or name.type != "identifier" or not span or span.type != "slice":
        return None
    return name.text or b"", (span.text or b"").replace(b" ", b"")


def _cut(node: Node) -> bytes | None:
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if not left or left.type != "pattern_list" or not right or right.type != "expression_list":
        return None
    if left.named_child_count != 2 or right.named_child_count != 2:
        return None
    a, b = map(_slice, right.named_children)
    if not a or not b or a[0] != b[0] or not re.fullmatch(rb":(?:\d+|[a-zA-Z_]\w*)", a[1]):
        return None
    return a[1][1:] if b[1] == a[1][1:] + b":" else None


def _protected_target(guard: Node, call: Node) -> str:
    """A handler may check the same expression as the assignment that failed."""
    block = guard.parent
    handler = block.parent if block else None
    if not handler or handler.type != "except_clause" or call.type != "call":
        return ""
    attempt = handler.parent
    body = attempt.child_by_field_name("body") if attempt else None
    # Multiple handlers and checks can refer to the same assignment. Bound
    # both the traversal and the text copied for each comparison.
    if not body or body.named_child_count != 1 or body.end_byte - body.start_byte > 512:
        return ""
    if call.end_byte - call.start_byte > 256:
        return ""
    expected = call.text
    stmt = body.named_children[0]
    if stmt.type != "expression_statement" or stmt.named_child_count != 1:
        return ""
    assignment = stmt.named_children[0]
    target = assignment.child_by_field_name("left")
    value = assignment.child_by_field_name("right")
    if assignment.type != "assignment" or not value or not target:
        return ""
    if target.type == "attribute":
        target = target.child_by_field_name("attribute")
    if not target or target.type != "identifier":
        return ""
    pending = [value]
    while pending:
        part = pending.pop()
        if part.type == "call" and part.text == expected:
            return (target.text or b"").decode()
        if part.type in ("call", "argument_list"):
            pending.extend(part.named_children)
    return ""


def _split_call(node: Node) -> bool:
    method = node.child_by_field_name("function")
    name = method.child_by_field_name("attribute") if method else None
    return node.type == "call" and name is not None and name.text in (b"split", b"rsplit")


def rejection(node: Node, words: Callable[[str], _Words]) -> Rejection | None:
    """Keep the operands of the condition that leads to this raise."""
    block = node.parent
    guard = block.parent if block else None
    if (
        not guard
        or guard.type not in ("if_statement", "elif_clause")
        or not node.named_child_count
        or not block
        or block.named_child_count != 1
        or not (test := guard.child_by_field_name("condition"))
    ):
        return None
    found: set[bytes] = set()
    # An identifier such as allow_negative is not a comparison with zero.
    modifiers: _Words = frozenset()
    if test.type == "comparison_operator" and test.child_count == 3:
        left, op, right = test.children
        if (
            right.text == b"0"
            and op.type in ("<", ">")
            and left.type in ("identifier", "attribute")
        ):
            modifiers = words("negative" if op.type == "<" else "positive")
        if op.type == "in" and left.text in (b'""', b"''"):
            modifiers = words("empty")
            # String splitting produces components even if the result is unnamed.
            if _split_call(right):
                modifiers |= words("component")
            if name := _protected_target(guard, right):
                found.update(words(name))
    pending = [test]
    while pending:
        part = pending.pop()
        if part.type == "identifier":
            found.update(words((part.text or b"").decode()))
        elif part.type in ("lambda", "true", "false", "not_operator"):
            return None
        elif part.type not in ("comment", "string"):
            pending.extend(part.named_children)
    return Rejection(frozenset(found), modifiers) if found else None


def split(node: Node, words: Callable[[str], _Words]) -> Split | None:
    if not (cut := _cut(node)) or not (left := node.child_by_field_name("left")):
        return None
    a, b = left.named_children
    if a.type != "identifier" or b.type != "identifier":
        return None
    width = int(cut) if len(cut) <= 2 and cut.isdigit() else 0
    return Split(words((a.text or b"").decode()), words((b.text or b"").decode()), width)


def leading(name: str) -> str:
    """Find the verb before dropping common words such as 'can'."""
    first = re.match(r"_*([A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|_|$))", name)
    return first[1] if first else ""


def call(node: Node) -> str:
    target = node.child_by_field_name("function")
    if target and target.type == "attribute":
        target = target.child_by_field_name("attribute")
    if target and target.type == "identifier" and target.text:
        return leading(target.text.decode())
    return ""


def _matches(request: Split, actual: Split) -> bool:
    def covers(left: _Words, right: _Words) -> bool:
        return (
            request.first <= left
            and request.second <= right
            and bool(request.first - right)
            and bool(request.second - left)
        )

    if request.width:
        return actual.width == request.width and covers(actual.first, actual.second)
    return covers(actual.first, actual.second) or covers(actual.second, actual.first)


def _supports(action: _Location, other: _Location, method: Method, terms: _Terms) -> bool:
    if method.declaration.qualified.split("::")[-2] != action.name:
        return False
    words = method.identifiers & action.words
    if operands := action.operands:
        return any(_matches(operands, pair) for pair in method.splits)
    if action.verb in terms("reject raise"):
        sign = action.words.intersection(terms("positive negative"))
        modifiers = sign | action.words.intersection(terms("empty"))
        objects = action.words - modifiers
        return any(
            modifiers <= guard.modifiers
            and objects <= guard.words | guard.modifiers
            and (objects & guard.words) - other.words
            for guard in method.rejections
        )
    return action.verb in method.verbs and words == action.words and bool(words - other.words)


def paths(
    catalog: FileCatalog, query: str, evidence: tuple[Method, ...], terms: _Terms
) -> tuple[str, ...]:
    pair = request(catalog, query, terms)
    if not pair:
        return ()
    for action, other in (pair, pair[::-1]):
        if not any(_supports(action, other, method, terms) for method in evidence):
            return ()
    return tuple(dict.fromkeys(loc.path for loc in pair))
