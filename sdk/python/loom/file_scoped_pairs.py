"""Locate two operations explicitly scoped to named Python classes."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import (
    _COMMAND,
    _REPORT_REQUEST,
    _SEPARATOR,
    _TEMPORAL,
    ClassRole,
    class_roles,
    paired_locations,
    sentences,
    simple_report,
)
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
    class_report,
    class_request,
)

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
OTHER_CLASS_TARGET = re.compile(
    r"n['’]t\b|\b(?:not|no|never|cannot|neither|nor|or|then|except|excluding|instead|without|"
    r"whether|unless|rather|but|also|alongside|plus|including|another|"
    r"avoid|avoids|references?|callers?|callees?|helpers?|"
    r"methods|functions|files|paths|classes|definitions?|declarations?)\b",
    re.I,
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


def supports_class_operands(catalog: FileCatalog) -> bool:
    return (
        len(catalog._modules) >= 2
        and all(m.path.endswith(".py") for m in catalog._modules)
        and sum(m.size_bytes or 0 for m in catalog._modules) <= 1024 * 1024
    )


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
    separator = "." if cls.path.endswith(".java") else "::"
    target = cls.qualified + separator + label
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


class Result(NamedTuple):
    cached: _Words = frozenset()
    registry: _Words = frozenset()
    transform: _Words = frozenset()
    condition: _Words = frozenset()
    inputs: _Words = frozenset()
    operation: str = ""


class MappingKey(NamedTuple):
    field: bytes
    terms: _Words
    spellings: _Words


class ObservationSite(NamedTuple):
    test: _Words
    verb: _Words
    operation: _Words
    receiver: _Words
    arguments: tuple[_Words, ...]


class Method(NamedTuple):
    declaration: _Declaration
    operation: _Words
    verbs: _Words
    body: _Words
    splits: tuple[Split, ...]
    rejections: tuple[Rejection, ...]
    conditions: tuple[_Words, ...]
    inputs: frozenset[bytes] = frozenset()
    returned: Result = Result()
    choices: tuple[tuple[_Words, _Words, tuple[_Words, ...]], ...] = ()
    invocations: tuple[tuple[_Words, tuple[_Words, ...]], ...] = ()
    reinserted_keys: tuple[MappingKey, ...] = ()
    key_domains: tuple[tuple[bytes, _Words, bytes], ...] = ()
    condition_operands: tuple[_Words, ...] = ()
    observations: tuple[ObservationSite, ...] = ()
    handlers: tuple[bytes, ...] = ()

    @property
    def identifiers(self) -> _Words:
        return self.operation | self.body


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


class SharedFile(NamedTuple):
    path: str
    first: str
    second: str
    left: bytes
    right: bytes
    report: _Words
    modifiers: _Words

    def supported(self, methods: tuple[Method, ...]) -> bool:
        # Each method must connect its own detail to the same reported input.
        left: set[bytes] = set()
        right: set[bytes] = set()
        for method in methods:
            owner = method.declaration.qualified.rpartition("::")[0]
            if owner not in (self.first, self.second):
                continue
            body = method.body
            if owner == self.first and self.left in body:
                left.update(self.report & body)
            if owner == self.second and self.right in body:
                right.update(self.report & body)
        return bool(left & right)


_ALSO = re.compile(
    r"\b(?:along|together|paired|combined|coupled|joined) with\b"
    r"|\b(?:followed|besides|additionally|separately)\b"
    r"|\b(?:as well as|in (?:tandem|conjunction) with|in addition to)\b",
    re.I,
)
_MORE_ACTIONS = re.compile(
    _ALSO.pattern + r"|\b(?:method|function|handlers?|routines?|callbacks?|branches)\b"
    r"|\b(?:part|code|logic|source|implementation) (?:that|for|of|in|which)\b",
    re.I,
)
_SEPARATE = re.compile(
    r"\b(?:files?|paths?|modules?|packages?|(?:sub)?(?:folders?|dirs?|director(?:y|ies)|trees?)|"
    r"repos?|repositor(?:y|ies)|locations?|separate|different|distinct|other|elsewhere|"
    r"additional|alternate|unrelated|second|third|only|exclusively)\b",
    re.I,
)
# The listing can cover just one subtree. An absent directory name is
# no evidence that a location constraint can be ignored.
_SCOPE = re.compile(
    r"\b(?:under|within|inside|outside|below|beneath|underneath|above|over|at|near|"
    r"in(?! (?:the )?(?:absence|case|event) of)|from(?! (?:an?|the) ))\b",
    re.I,
)
_QUALIFIER = re.compile(
    r"\b(?:in|from|against|with|by|via|using|despite|although|so that|at|to|"
    r"under|within|through|around|into|over|between|per|like|about|whose|that)\b",
    re.I,
)

_TRAILING = re.compile(
    r"[a-z]+ly|clockwise|otherwise|backwards?|forwards?|today|tomorrow|yesterday|twice|often|sometimes|always|"
    r"soon|later|earlier|everywhere|elsewhere|together|apart|here|there|offline|online|overnight|"
    r"late|next|upfront|afterwards?",
    re.I,
)


_ACTION = re.compile(r"([a-z]+) (?:(?:an?|the|each|every) )?(?:([a-z]+) )?([a-z]+)")
_ADVERB = re.compile(
    r"always|still|already|often|sometimes|even|now|first|just|again|really|[a-z]+ly"
)


def _object(action: str, terms: _Terms) -> tuple[bytes, _Words] | None:
    # Keep one verb, an optional determiner, at most one modifier, and a
    # simple object. Neither the predicate nor a condition can supply it.
    head = _SEPARATOR.split(action, maxsplit=1)[0]
    head = _TEMPORAL.split(head, maxsplit=1)[0]
    head = _QUALIFIER.split(head, maxsplit=1)[0].strip()
    tail = action[len(head) :]
    if _COMMAND.search(tail) or _REPORT_REQUEST.search(tail) or "you" in tail.split():
        return None
    while head:
        first, _, rest = head.partition(" ")
        if not _ADVERB.fullmatch(first) or first in {"apply", "supply", "multiply", "reply"}:
            break
        head = rest
    match = _ACTION.fullmatch(head)
    if not match or _TRAILING.fullmatch(match[3]):
        return None
    word = next(terms(match[3]), None)
    verb = next(terms(match[1]), None)
    modifier = frozenset(terms(match[2] or ""))
    if not word or not verb or word == verb or word in modifier or (match[2] and not modifier):
        return None
    return word, modifier


def directories_agree(catalog: FileCatalog, query: str, *paths: str) -> bool:
    # A bare directory name can also restrict the search to another subtree.
    words = set(re.findall(r"[a-z0-9_-]+", query.lower()))
    for path in paths:
        words.difference_update(path.lower().split("/")[:-1])
    return not any(words.intersection(m.path.lower().split("/")[:-1]) for m in catalog._modules)


def restricted_location(text: str) -> bool:
    return bool(
        _SCOPE.search(text)
        or _SEPARATE.search(text)
        or re.search(
            r"\b(?:from|on|against|using|as[ -]+of|checkout|branch|tag|ref|commit|"
            r"revision|version|fork|HEAD)\b",
            text,
            re.I,
        )
    )


def unscoped_report(text: str) -> bool:
    """A location attached to the class in the report still restricts the answer."""
    return class_report(text) and not restricted_location(text)


def confirmed_paths(
    catalog: FileCatalog,
    query: str,
    paths: tuple[str, ...],
    anchors: set[str],
    methods: tuple[Method, ...],
) -> tuple[str, ...]:
    """Narrow an already confirmed pair when both classes live in one file."""
    if len(anchors) != 2 or not methods or not (roles := class_roles(query)):
        return paths
    pair = paired_locations(query)
    if not pair:
        return paths
    if pair.report:
        # A number or an acronym can name an input. "The next" modifies
        # that input. It introduces no further request.
        report = re.sub(r"\b(?:[0-9]+|[A-Z]{2,})\b", "value", pair.report)
        report = re.sub(r"\bthe next ", "the following ", report, flags=re.I)
        if class_request(pair.report) or not simple_report(report):
            return paths
    # A class such as User can start with the same letters as a caller
    # request. Check the report and the actions without their subjects.
    context = " ".join(f"{pair.report} {roles[0].action} {roles[1].action}".split())
    if (
        anchors != {role.name for role in roles}
        # A decision about whether to act still belongs to its named
        # class. Other targets can require the second file.
        or any(hit[0].lower() != "whether" for hit in OTHER_CLASS_TARGET.finditer(context))
        or _ALSO.search(context)
        or re.search(
            r"\b(?:call\w*|invok\w*|invocations?|usages?|use\w*|using|refer\w*|consum\w*|"
            r"includ\w*|sites?|dependen\w*|together|with|"
            r"roots?|top[ -]?level|parents?|siblings?|directly)\b",
            context,
            re.I,
        )
        or _SCOPE.search(re.sub(r"\bin (?:an?|the) ", " ", query, flags=re.I))
        or _SEPARATE.search(context)
        or _OTHER_OWNER.search(query)
        or _OTHER_INTENT.search(query)
    ):
        return paths
    first, second = (indexed_class(catalog, role.name) for role in roles)
    if (
        not first
        or not second
        or first.path != second.path
        or not directories_agree(catalog, query, first.path)
    ):
        return paths

    # Compare whole components. A filename can contain a verb from
    # the question without the question naming that file.
    def phrase(text: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", text.lower()))

    owner = first.path.split("/")[:-1]
    question = f" {phrase(query)} "
    for path in paths:
        if path == first.path:
            continue
        *dirs, file = path.split("/")
        common = 0
        for part, other in zip(owner, dirs, strict=False):
            if part != other:
                break
            common += 1
        competing = dirs[common:]
        competing.append(file.rsplit(".", 1)[0])
        if any(f" {phrase(name)} " in question for name in competing):
            return paths
    # Each direct method has already passed both source range checks.
    # A matching word in a second preview file does not make it an owner.
    owners = {
        m.declaration.qualified.rpartition("::")[0] for m in methods if m.declaration.path in paths
    }
    return (first.path,) if {first.qualified, second.qualified} <= owners else paths


def reported_classes(
    catalog: FileCatalog, query: str, terms: _Terms
) -> SharedFile | RelatedActions | None:
    """Find two named classes that can account for both questions in a report."""
    if "  " in query:
        return None
    pair = paired_locations(query)
    if not pair or not pair.report or not (roles := class_roles(query)):
        return None
    names = {v.name for v in roles}
    if (
        _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _EXCLUSION.search(query)
        or OTHER_CLASS_TARGET.search(query)
        or _SEPARATE.search(query)
        or any(_MORE_ACTIONS.search(v.action) or _SCOPE.search(v.action) for v in roles)
        or set(_ordered_anchors(query)) - names
        or any(n in catalog._owners and n not in names for n in re.findall(r"\b[A-Z]\w*\b", query))
        or any(len(re.findall(rf"\b{name}\b", query)) != 1 for name in names)
    ):
        return None
    a, b = (indexed_class(catalog, v.name) for v in roles)
    if not a or not b or not _locations(query, (a.path, b.path)):
        return None
    if not directories_agree(catalog, query, a.path, b.path):
        return None
    for cls in (a, b):
        if not any(indexed_method(cls, label, rows) for label, rows in catalog._owners.items()):
            return None
    if a.path != b.path:
        if re.search(r"\bbranch(?:es)?\b", query, re.I):
            return None
        return _related_actions(pair.report, roles, a, b, terms)
    if (
        not simple_report(pair.report)
        or _SCOPE.search(pair.report)
        or max(a.start, b.start) <= min(a.end, b.end)
    ):
        return None
    subjects = set(terms(a.name + " " + b.name))
    left, right = (frozenset(terms(v.action)) for v in roles)
    # Even a prompt word such as "branch" in "which branch in Ticket"
    # is part of the question. It cannot independently link the methods.
    questions = sentences(query)[-1].text
    report = frozenset(terms(pair.report)).difference(terms(questions))
    if not report:
        return None

    first, second = (_object(v.action, terms) for v in roles)
    if not first or not second:
        return None
    x, y = first[0], second[0]
    if x in subjects or x in right or y in subjects or y in left:
        return None
    modifiers = (first[1] | second[1]).difference(terms(pair.report))
    return SharedFile(a.path, a.qualified, b.qualified, x, y, report, modifiers)


class _Details(NamedTuple):
    words: _Words
    bounds: _Words = frozenset()
    guard: _Words = frozenset()


class RelatedActions(NamedTuple):
    owners: tuple[str, str]
    paths: tuple[str, str]
    details: tuple[_Details, _Details]
    names: tuple[_Words, _Words]
    report: _Words

    def supported(self, methods: tuple[Method, ...]) -> bool:
        """Require separate details, with a reported value used alongside the other subject."""
        covered: set[str] = set()
        together = False
        for method in methods:
            owner = method.declaration.qualified.rpartition("::")[0]
            if owner not in self.owners:
                continue
            i = self.owners.index(owner)
            other = self.names[1 - i]
            request = self.details[i]
            if not request.bounds <= method.body:
                continue
            if request.guard and not any(request.guard <= c for c in method.conditions):
                continue
            details = method.body & request.words
            # A mention of the second class alone explains neither operation.
            if not (specific := details - other):
                continue
            covered.add(owner)
            if specific & self.report and details & other:
                together = True
        return together and len(covered) == 2


def _nouns(text: str) -> str:
    # An article can make a request word an ordinary noun.
    return re.sub(r"\b(an?|the) list\b", r"\1 collection", text, flags=re.I)


def _details(action: str, terms: _Terms) -> _Details | None:
    verb, _, tail = action.partition(" ")
    if (
        _ADVERB.fullmatch(verb)
        or _SEPARATOR.search(action)
        or _COMMAND.search(tail)
        or _REPORT_REQUEST.search(_nouns(tail))
        or re.search(
            r"\b(?:you|they|we|i|it|he|she|must|should|that|which|is|are|was|were)\b", tail, re.I
        )
    ):
        return None
    # A condition such as "on payment failure" cannot supply the object.
    # Check an explicit decision input against a predicate and check
    # both endpoints of a placement against the same method.
    guard = bounds = frozenset[bytes]()
    if decision := re.search(r" based on (?:the )?([a-zA-Z]+)(?: mode| state)?$", tail):
        tail = tail[: decision.start()]
        guard = frozenset(terms(decision[1]))
        if len(guard) != 1:
            return None
    elif span := re.search(r" after (?:an?|the) ([a-zA-Z]+) before (?:an?|the) ([a-zA-Z]+)$", tail):
        tail = tail[: span.start()]
        bounds = frozenset(terms(span[1] + " " + span[2]))
        if len(bounds) != 2:
            return None
    # A source of the value is not an operand of the handoff.
    tail = re.sub(r" returned by (?:the|an?) [a-z]+(?= to )", "", tail, count=1)
    groups = tail.split(" to ")
    if len(groups) > 2 or re.search(r"\b(?:before|after|by|on)\b", tail):
        return None
    for group in groups:
        item = re.sub(r"^(?:an?|the) ", "", group)
        if (
            not re.fullmatch(r"[a-zA-Z]+(?: [a-zA-Z]+)?", item)
            or re.search(r"\w+(?:ing|ly)\b", item)
            or _TRAILING.fullmatch(item.split()[-1])
        ):
            return None
    words = (frozenset(terms(" ".join(groups))) | guard | bounds).difference(terms("self cls"))
    return _Details(words, bounds, guard)


def _related_actions(
    report: str, roles: tuple[ClassRole, ClassRole], a: _Declaration, b: _Declaration, terms: _Terms
) -> RelatedActions | None:
    if not simple_report(_nouns(report)) or _SCOPE.search(
        re.sub(r" in [a-z]+ (?:mode|state)$", "", report)
    ):
        return None
    first, second = (frozenset(terms(r.name)) for r in roles)
    left, right = (_details(r.action, terms) for r in roles)
    if not left or not right:
        return None
    words = left.words - right.words - first, right.words - left.words - second
    seen = frozenset(terms(report)) - first - second
    if (
        not words[0] - second
        or not words[1] - first
        or not any(
            item & other and item & seen for item, other in zip(words, (second, first), strict=True)
        )
    ):
        return None
    details = left._replace(words=words[0]), right._replace(words=words[1])
    return RelatedActions(
        (a.qualified, b.qualified), (a.path, b.path), details, (first, second), seen
    )
