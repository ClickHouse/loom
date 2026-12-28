"""Bind a Python decode handler and a second class operation to their own methods."""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences, simple_report
from loom.file_scoped_pairs import directories_agree, indexed_class, restricted_location
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _locations, class_request
from loom.file_validators import _digest

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_scoped_pairs import Method

_OWNER = r"([A-Z][A-Za-z0-9_]*)"
_ACTION = rf"(?i:how|where) does {_OWNER} "
_FAILURE = re.compile(
    rf"{_ACTION}(?:report|signal|raise|handle) (?:an? )?decod(?:e|ing) (?:failure|error)"
)
_PREFIX = re.compile(
    rf"{_ACTION}(?:test|check) (?:for a match at the (?:start|beginning) of "
    r"(?:the )?(?:text|input|string)|"
    r"(?:if|whether) (?:the )?(?:text|input|string) (?:starts|begins) with a match)"
)
_ORIGIN = re.compile(
    rf"{_ACTION}(?:get|take|read|pull|copy|obtain) (the|that|this) ([a-z]+)(?: from)?"
)
_CODEC = r"(?i:utf[-_]?(?:8|16|32)|ascii|latin[-_]?1|iso[-_]?8859[-_]1)"
_CONDITION = (
    r"(?:if|when) (?:the|those|these|its) bytes "
    rf"(?:fail to decode as|aren't valid|are not valid|cannot be decoded as) ({_CODEC})"
)
_ENCODING = rf"(?i:which|what) (?:encoding|codec) does {_OWNER} (?:try|use)"
_AFTER = re.compile(rf"{_ENCODING} {_CONDITION}")
_BEFORE = re.compile(rf"(?i:{_CONDITION}), {_ENCODING}")


def _codec(name: str) -> str:
    result = name.lower().replace("-", "").replace("_", "")
    return "latin1" if result == "iso88591" else result


class Request(NamedTuple):
    paths: tuple[str, str]
    keys: tuple[tuple[str, bytes], tuple[str, bytes]]

    def supported(self, methods: tuple[Method, ...]) -> bool:
        found = Counter(
            (method.declaration.qualified.rpartition("::")[0], key)
            for method in methods
            for key in method.handlers
        )
        return all(found[key] == 1 for key in self.keys)


def _report(text: str) -> bool:
    if not text:
        return True
    text = re.sub(_CODEC, "encoding", text)
    # An error message or log is an observation, not a source directory.
    text = re.sub(r"^((?:our|the|my) logs?) show ", r"\1 contain ", text, flags=re.I)
    text = re.sub(r"\bin (?:our|the|my) logs?\b", "logged", text, flags=re.I)
    text = re.sub(r"\bin an? (?:[A-Z]+ )?(?:error|exception|warning|message)\b", "message", text)
    # A valid or malformed code is an input, not a request for source.
    text = re.sub(r"\b(valid|invalid|malformed) code\b", r"\1 identifier", text, flags=re.I)
    # The two observations can share a subject.
    text = re.sub(r" but (?=accepts |reports |flags |allows )", " but it ", text)
    text = re.sub(r"\b(?:added|tacked|tagged) on\b", "appended", text)
    return bool(
        simple_report(text)
        and not class_request(text)
        and not restricted_location(text)
        and not _OTHER_INTENT.search(text)
        and not re.search(r"\b(?:never|not|no|cannot|can't|ignore[sd]?)\b", text, re.I)
    )


def _roles(first: str, second: str, report: str) -> tuple[str, bytes, str, bytes] | None:
    if (failure := _FAILURE.fullmatch(first)) and (prefix := _PREFIX.fullmatch(second)):
        codecs = {_codec(v) for v in re.findall(_CODEC, report)}
        if len(codecs) > 1:
            return None
        return failure[1], _digest("raise:" + next(iter(codecs), "")), prefix[1], _digest("match")
    if not (origin := _ORIGIN.fullmatch(first)):
        return None
    field = origin[3]
    if (report or origin[2] != "the") and field not in report.lower().split():
        return None
    if after := _AFTER.fullmatch(second):
        owner, codec = after.groups()
    elif before := _BEFORE.fullmatch(second):
        codec, owner = before.groups()
    else:
        return None
    if any(_codec(v) != _codec(codec) for v in re.findall(_CODEC, report)):
        return None
    return origin[1], _digest("copy:" + field), owner, _digest(f"retry:{field}:{_codec(codec)}")


def _parts(query: str) -> tuple[list[str], str, bool] | None:
    if (
        len(query) > 256
        or " and " not in query.lower()
        or not re.search(r"\b(?:decod\w*|encoding|codec)\b", query, re.I)
    ):
        return None
    parts = sentences(re.sub(" +", " ", query))
    if not 1 <= len(parts) <= 2:
        return None
    report = parts[0].text if len(parts) == 2 else ""
    clauses = re.split(r",? and ", parts[-1].action)
    if len(clauses) != 2:
        return None
    return clauses, report, bool(report and parts[0].asked)


def needs_verification(catalog: FileCatalog, query: str) -> bool:
    """A conflicting observation must not turn a handler check into a name lookup."""
    if not (parts := _parts(query)) or not all(m.path.endswith(".py") for m in catalog._modules):
        return False
    first, second = parts[0]
    return any(
        (_FAILURE.fullmatch(left) and _PREFIX.fullmatch(right))
        or (_ORIGIN.fullmatch(left) and (_BEFORE.fullmatch(right) or _AFTER.fullmatch(right)))
        for left, right in ((first, second), (second, first))
    )


def request(catalog: FileCatalog, query: str) -> Request | None:
    if not (parts := _parts(query)) or _EXCLUSION.search(query) or _OTHER_OWNER.search(query):
        return None
    clauses, report, asked = parts
    if asked or not _report(report):
        return None
    for reverse in (False, True):
        if roles := _roles(clauses[0], clauses[1], report):
            first, action, second, other = roles
            # Only here has the grammar established that "test" is the verb.
            locations = query
            if _PREFIX.fullmatch(clauses[1]):
                locations = re.sub(rf"(\bdoes +{second} +)test\b", r"\1check", query)
            a = indexed_class(catalog, first)
            b = indexed_class(catalog, second)
            if (
                not a
                or not b
                or a.path == b.path
                or not all(m.path.endswith(".py") for m in catalog._modules)
                or not directories_agree(catalog, query, a.path, b.path)
                or not _locations(locations, (a.path, b.path))
            ):
                return None
            paths = (b.path, a.path) if reverse else (a.path, b.path)
            return Request(paths, ((a.qualified, action), (b.qualified, other)))
        clauses.reverse()
    return None


# Match individual parsed statements. A literal or a nested function must never
# establish a method's action.
_READ = re.compile(rb"([a-zA-Z_]\w*)\.([a-z]+)\s*=\s*\1\.[a-zA-Z_]\w*\.\2")
_TEST = re.compile(rb"self\.(?:pattern|regex|regexp|expression)\.match\(\s*\w+\s*\)\s+is\s+None")
_DECODE = re.compile(rb"(\w+)\s*=\s*self\.([a-z]+)\.decode\(\s*['\"]([a-zA-Z0-9_-]+)['\"]\s*\)")
_RAISE = re.compile(
    rb"raise\s+(?:\w+\.)*\w+\(\s*['\"]invalid_([a-zA-Z0-9_-]+)['\"]\s*\)(?:\s+from\s+\w+)?"
)


def _single(block: Node | None) -> Node | None:
    if not block or block.type != "block":
        return None
    statements = [v for v in block.named_children if v.type != "comment"]
    return statements[0] if len(statements) == 1 else None


def _method(node: Node) -> Node | None:
    """Do not credit a statement after an unconditional exit in its own block."""
    while parent := node.parent:
        if parent.type == "function_definition":
            return parent
        if parent.type == "block":
            if parent.named_child_count > 128:
                return None
            prior = node.prev_named_sibling
            while prior:
                if prior.type in {
                    "return_statement",
                    "raise_statement",
                    "break_statement",
                    "continue_statement",
                }:
                    return None
                prior = prior.prev_named_sibling
            guard = parent.parent
            if (
                guard
                and guard.type == "if_statement"
                and (test := guard.child_by_field_name("condition"))
            ):
                if test.type in {"false", "none", "integer"}:
                    return None
        node = parent
    return None


def _input(fn: Node, test: Node) -> bool:
    call = test.named_child(0)
    args = call.child_by_field_name("arguments") if call else None
    value = args.named_child(0) if args else None
    params = fn.child_by_field_name("parameters")
    if not value or value.type != "identifier" or not params or value.text == b"self":
        return False
    for entry in params.named_children:
        if entry.type == "typed_parameter":
            entry = entry.named_children[0]
        if entry.type == "identifier" and entry.text == value.text:
            return True
    return False


def evidence(node: Node) -> tuple[bytes, ...]:
    if node.type == "assignment":
        if (
            node.end_byte - node.start_byte < 256
            and (copy := _READ.fullmatch(node.text or b""))
            and _method(node)
        ):
            return (_digest("copy:" + copy[2].decode()),)
        return ()
    if node.type == "if_statement":
        test = node.child_by_field_name("condition")
        if test and test.type == "comparison_operator" and _TEST.fullmatch(test.text or b""):
            failure = _single(node.child_by_field_name("consequence"))
            if (
                failure
                and failure.type == "raise_statement"
                and (fn := _method(node))
                and _input(fn, test)
            ):
                return (_digest("match"),)
        return ()
    children = [c for c in node.named_children if c.type != "comment"]
    if len(children) != 2 or children[1].type != "except_clause":
        return ()
    body, handler = children
    exception = handler.child_by_field_name("value")
    if not exception or not re.fullmatch(rb"UnicodeDecodeError(?: as \w+)?", exception.text or b""):
        return ()
    source = _single(body)
    result = _single(handler.named_children[-1])
    if not source or not result or not _method(node):
        return ()
    if result.type == "raise_statement" and (error := _RAISE.fullmatch(result.text or b"")):
        if source.type == "return_statement" and any(
            c.type == "call" for c in source.named_children
        ):
            return _digest("raise:"), _digest("raise:" + _codec(error[1].decode()))
    initial = _DECODE.fullmatch(source.text or b"")
    retry = _DECODE.fullmatch(result.text or b"")
    if not initial or not retry or initial.groups()[:2] != retry.groups()[:2]:
        return ()
    if not all(re.fullmatch(_CODEC, item[3].decode()) for item in (initial, retry)):
        return ()
    codec = _codec(initial[3].decode())
    if codec == _codec(retry[3].decode()):
        return ()
    return (_digest(f"retry:{initial[2].decode()}:{codec}"),)
