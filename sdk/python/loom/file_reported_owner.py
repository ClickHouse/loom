"""Separate a conditional question about one Python class from a two-class report."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import _COMMAND, sentences, simple_report
from loom.file_scoped_pairs import Result, directories_agree, indexed_class, restricted_location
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
    from collections.abc import Callable, Iterator

    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_scoped_pairs import Method

_SCOPE = re.compile(
    r"\b(?:file|files|path|paths|modules?|packages?|directories|directory|sources?|"
    r"implementations?|definitions?|locations?|branch(?:es)?|repositories|repository|"
    r"caller|callee|instead|alternate|other|another|different|separate|both|"
    r"should|must|required|needed|also|including|included|show[n]?|under|"
    r"within|outside|inside|checkout|revision|tagged|commit|version|fork|main)\b",
    re.I,
)
_QUESTION = re.compile(
    r"(How|Where|What) does ([A-Z]\w*) ([a-z]+)(?: (?:the |an? )?([a-zA-Z-]+(?: [a-zA-Z]+)?))? "
    r"(when|if|whose) ([a-zA-Z]+(?: [a-zA-Z]+){1,10})",
    re.ASCII,
)


def _primary(body: Node) -> Node | None:
    for step in body.named_children:
        if step.is_extra:
            continue
        if (
            step.type == "expression_statement"
            and step.named_child_count == 1
            and (first := step.named_child(0))
            and first.type == "string"
        ):
            continue
        return step
    return None


def _registry(statement: Node, words: Callable[[str], frozenset[bytes]]) -> frozenset[bytes]:
    """A size check must guard a lookup of the same dictionary's only key."""
    text = statement.text or b""
    if len(text) > 512 or b"next" not in text:
        return frozenset()
    try:
        tree = ast.parse(text)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return frozenset()
    match tree.body:
        case [
            ast.Return(
                ast.BoolOp(
                    ast.And(),
                    [
                        ast.Call(ast.Name("isinstance"), [ast.Name(name), ast.Name("dict")], []),
                        ast.Compare(
                            ast.Call(ast.Name("len"), [ast.Name(sized)], []),
                            [ast.Eq()],
                            [ast.Constant(1)],
                        ),
                        ast.Compare(
                            ast.Call(
                                ast.Name("next"),
                                [ast.Call(ast.Name("iter"), [ast.Name(source)], [])],
                                [],
                            ),
                            [ast.In()],
                            [ast.Attribute(_, field)],
                        ),
                    ],
                )
            )
        ] if name == sized == source:
            return words(field)
    return frozenset()


def _handling(step: Node, tail: list[Node], words: Callable[[str], frozenset[bytes]]) -> Result:
    """The emitted dictionary must use the extracted key and its value."""
    if (
        step.type != "expression_statement"
        or len(tail) != 1
        or tail[0].type != "return_statement"
        or tail[0].end_byte - step.start_byte > 512
    ):
        return Result()
    pair = re.fullmatch(rb"(\w+) = next\(iter\((\w+)\)\)", step.text or b"")
    if not pair:
        return Result()
    try:
        tree = ast.parse(tail[0].text or b"")
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return Result()
    match tree.body:
        case [
            ast.Return(
                ast.Dict(
                    [out],
                    [
                        ast.Call(
                            ast.Attribute(_, name),
                            [ast.Subscript(ast.Name(source), ast.Name(key))],
                            [],
                        )
                    ],
                )
            )
        ] if key.encode() == pair[1] and source.encode() == pair[2] and source != key:
            if isinstance(out, ast.Name) and out.id == key:
                return Result(transform=words(name))
            if isinstance(out, ast.JoinedStr) and any(
                isinstance(n, ast.FormattedValue)
                and isinstance(n.value, ast.Name)
                and n.value.id == key
                for n in out.values
            ):
                return Result(transform=words(name))
    return Result()


def _inputs(
    value: Node, assignments: list[Node], words: Callable[[str], frozenset[bytes]]
) -> frozenset[bytes]:
    """Trace the returned expression through its local assignments, backwards."""
    start = assignments[0].start_byte if assignments else value.start_byte
    if len(assignments) > 8 or value.end_byte - start > 1024:
        return frozenset()
    names: set[str] = set()
    fields: set[str] = set()

    def visit(expr: ast.expr) -> None:
        for part in ast.walk(expr):
            if isinstance(part, ast.Name):
                names.add(part.id)
            elif isinstance(part, ast.Attribute):
                fields.add(part.attr)

    try:
        visit(ast.parse(value.text or b"", mode="eval").body)
        for node in reversed(assignments):
            match ast.parse(node.text or b"").body:
                case [ast.Assign([ast.Name(name)], source)] if name in names:
                    names.remove(name)
                    visit(source)
                case _:
                    return frozenset()
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return frozenset()
    return words(" ".join(sorted(fields | names)))


def returned(body: Node, words: Callable[[str], frozenset[bytes]]) -> Result:
    """Keep the returned value separate from other identifiers in the method."""
    empty = Result()
    step = _primary(body)
    if not step:
        return empty
    if step.type == "return_statement":
        return Result(registry=_registry(step, words))
    steps = [n for n in body.named_children if not n.is_extra]
    tail = steps[steps.index(step) + 1 :]
    if step.type != "if_statement":
        return _handling(step, tail, words)
    test = step.child_by_field_name("condition")
    block = step.child_by_field_name("consequence")
    if not test or not block or test.end_byte - test.start_byte > 128:
        return empty
    result = _primary(block)
    if not result or result.type != "return_statement" or not result.named_child_count:
        return empty
    checked = re.fullmatch(rb"self\.(\w+) is not None", test.text or b"")
    if checked and result.text == b"return self." + checked[1]:
        return Result(cached=words(checked[1].decode()))
    # Both paths must return a value. Check the operation on the path
    # where the caller supplies the input named in the condition.
    if not tail or any(
        n.type != "expression_statement"
        or not n.named_child_count
        or n.named_child(0).type != "assignment"
        for n in tail[:-1]
    ):
        return empty
    last = tail[-1]
    if (
        sum(not n.is_extra for n in block.named_children) != 1
        or last.type != "return_statement"
        or not last.named_child_count
        or step.child_by_field_name("alternative")
    ):
        return empty
    ordinary, guarded = last.named_child(0), result.named_child(0)
    if test.type == "not_operator":
        ordinary, guarded = guarded, ordinary
        if not test.named_child_count:
            return empty
        test = test.named_child(0)
    if ordinary.type != "attribute" or guarded.type not in ("call", "binary_operator"):
        return empty
    try:
        check = ast.parse(test.text or b"", mode="eval").body
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return empty
    # Match the tested field or literal key, excluding defaults and comments.
    match check:
        case ast.Attribute(_, field):
            condition = words(field)
        case ast.Call(ast.Attribute(_, "get"), [ast.Constant(str() as key)], []):
            condition = words(key)
        case _:
            return empty
    args = _inputs(guarded, tail[:-1] if guarded == last.named_child(0) else [], words)
    return Result(operation=guarded.type, condition=condition, inputs=args)


class Subject(NamedTuple):
    owner: _Declaration
    report: str
    verb: str
    operand: str
    relation: str
    clause: str

    def supports(
        self, methods: tuple[Method, ...], terms: Callable[[str], Iterator[bytes]]
    ) -> bool:
        """Check the request against direct methods in the requested class only."""
        members = [
            m
            for m in methods
            if m.declaration.qualified.rpartition("::")[0] == self.owner.qualified
        ]
        if not self.operand:
            target = re.search(r"\b(?:the|its|my) ([a-z]+) again$", self.clause)
            if not target:
                return False
            expected = frozenset(terms(target[1]))
            return bool(
                expected
                and expected <= frozenset(terms(self.report))
                and any(expected <= m.operation & m.returned.cached for m in members)
            )
        if self.relation == "whose":
            details = frozenset(terms(self.clause.split()[-1]))
            prop = frozenset(terms("key"))
            return bool(
                details
                and prop
                and any(details <= m.returned.registry for m in members)
                and any(details <= m.returned.transform and prop <= m.body for m in members)
            )
        expected = frozenset(terms(self.operand))
        tail = frozenset(terms(" ".join(self.clause.split()[-2:])))
        operation = "binary_operator" if self.verb in {"calculate", "compute"} else "call"
        return (
            len(tail) == 2
            and bool(expected)
            and any(
                expected <= m.operation
                and m.returned.operation == operation
                and tail <= m.returned.condition | m.returned.inputs
                and bool(tail & m.returned.inputs)
                and bool(tail & m.returned.condition)
                for m in members
            )
        )


def _report(lead: str, anchors: tuple[str, ...]) -> bool:
    # A class can itself be the subject. A test run can be the event
    # even when the question asks about the implementation.
    text = lead
    for name in anchors:
        text, count = re.subn(rf"\b{re.escape(name)}\b", "Identifier", text)
        if count > 1:
            return False
    if re.search(r"(?<![A-Za-z])-|-(?![A-Za-z])", text):
        return False
    if text.startswith("Identifier "):
        text = "The " + text
    text = re.sub(r"^((?:The|Our|My) Identifier) test ", r"\1 ", text)
    text = re.sub(r"( during (?:a|the) [a-z]+) check\b", r"\1", text)
    # A second clause can request both classes without spelling either
    # name again. Accept only observations about what ran or changed.
    clauses = re.split(
        r", *| (?:and|or|then|but|so|thus|now|also|next|plus|yet|hence|therefore) ",
        text,
        flags=re.I,
    )
    if len(clauses) > 1 and not (
        len(clauses) == 2
        and re.fullmatch(
            r"(?:the |its |my |our )[a-z]+(?: [a-z]+){0,2} "
            r"(?:changes?|differs?|fails?|runs?(?: (?:only )?(?:once|twice|again))?|"
            r"(?:stays?|remains?) (?:the same|unchanged|fixed|empty))",
            clauses[1],
        )
    ):
        return False
    return (
        not _OTHER_INTENT.search(text)
        and not restricted_location(
            re.sub(r"\bin the [a-z]+ contents of\b|\bonly once\b", "", text)
        )
        and not class_request(re.sub(r"^(?:I|We) (?:noticed|saw|observed) ", "", text))
        and not re.search(
            r"\b(?:target|too|questions?|pair|classes|requests?|answers?|includes?|expects?|results?|outputs?)\b",
            text,
            re.I,
        )
        and not re.search(
            r"\b(?:to|from|for|on|at|with|by|then|before|after|in(?! the [a-z]+ contents of))\b",
            text,
            re.I,
        )
        and simple_report(text)
        and (
            bool(
                re.fullmatch(
                    r"(?:Our|The|My|An?) Identifier "
                    r"(?:calls|uses|reuses|wraps|runs|creates|loads|invokes) "
                    r"(?:(?:our|my|the|an?|one) )?Identifier(?: during (?:(?:an?|the) )?[a-z-]+)?",
                    clauses[0],
                )
            )
            or (
                text.count("Identifier") == 1
                and (
                    class_report(text)
                    or bool(
                        re.fullmatch(
                            r"(?:I|We) (?:noticed|saw|observed) (?:an?|the) (?:[a-z-]+ ){1,4}"
                            r"in the [a-z]+ contents of (?:an?|the) Identifier",
                            clauses[0],
                        )
                    )
                )
            )
        )
    )


def request(catalog: FileCatalog, query: str) -> Subject | None:
    parts = sentences(query)
    if len(parts) != 2 or parts[0].asked or not parts[1].asked:
        return None
    lead, question = parts[0].text, parts[1].text
    if not (hit := _QUESTION.fullmatch(question)):
        return None
    what, name, verb, obj, relation, clause = hit.groups()
    if (
        _EXCLUSION.search(query)
        or _OTHER_OWNER.search(query)
        or _OTHER_INTENT.search(question)
        or _SCOPE.search(query)
        or restricted_location(
            question.replace("only key", "key").removesuffix(" tag")
            if relation == "whose"
            else question
        )
        or re.search(
            r"\b(?:no|none|missing|absent|empty|unless|instead|nor|neither)\b", clause, re.I
        )
        or _COMMAND.search(query)
        or re.search(
            r"\b(?:and|or|if|to|when|that|then|also|not|never|except|no)\b",
            verb + " " + (obj or ""),
            re.I,
        )
        or (verb != "return" and re.search(r"\b(?:for|to|from|that|by)\b", clause, re.I))
        or re.search(
            r"\b(?:and|or|in|then|where|why|how|who|what|which|without|never|not|before|after|while|during)\b",
            clause,
            re.I,
        )
    ):
        return None
    if what == "What":
        if verb != "return" or obj or relation == "whose" or not clause.endswith(" again"):
            return None
    elif not obj or verb == "return":
        return None
    if relation == "whose" and not (
        verb in {"keep", "preserve", "handle", "encode"}
        and obj in ("one-item dictionary", "one-item dict")
        and re.fullmatch(
            r"(?:its )?only key (?:matches|equals|is) (?:an? |the )?(?:[a-z]+ )?[a-z]+", clause
        )
    ):
        return None
    if relation != "whose" and verb not in {
        "return",
        "calculate",
        "compute",
        "build",
        "rebuild",
        "reconstruct",
    }:
        return None
    anchors = _ordered_anchors(query)
    # Only refine a two-file name match. Do not create a new suggestion
    # when another rule already required an independent live preview.
    if len(anchors) != 2 or _ordered_anchors(question) != (name,) or not _report(lead, anchors):
        return None
    owner = indexed_class(catalog, name)
    other = indexed_class(catalog, next(n for n in anchors if n != name))
    if (
        not owner
        or not other
        or other.name not in parts[0].words
        or owner.path == other.path
        or not _locations(query, (owner.path, other.path))
        or not directories_agree(catalog, query, owner.path, other.path)
    ):
        return None
    return Subject(owner, lead, verb, obj or "", relation, clause)
