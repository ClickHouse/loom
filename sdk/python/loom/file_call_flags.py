"""Verify two indexed calls that select different stages of the same operation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom import file_passage_terms as terms
from loom.file_behaviors import _parser
from loom.file_candidate_lines import _verified
from loom.file_linked_preview import Assessment
from loom.file_options import _child, _items, _nodes, _text
from loom.file_selection import LinkedPair, _locations
from loom.file_sources import _FILE_BYTES, _digest

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import _Declaration

_FUNCTIONS = (
    "function_definition",
    "function_declaration",
    "method_definition",
    "method_declaration",
)


def _stages(
    request: Assessment, head: str
) -> tuple[_Declaration, _Declaration, _Declaration] | None:
    matches = request.matches
    if (
        len(matches) < 2
        or matches[0].path != head
        or next(iter(request.preview)) != head
        or matches[0].score <= matches[1].score
        or matches[0].local < 2
        or not re.search(r"\b(?:before|after)\b", request.query, re.I)
    ):
        return None
    peers = {m.path for m in matches if m.score * 2 >= matches[0].score and m.local >= 2}
    groups: dict[_Declaration, list[_Declaration]] = defaultdict(list)
    for link in request.sources.catalog._links:
        caller, target = link.caller, link.target
        if (
            link.kind == "calls"
            and caller.path == head
            and target.path in peers
            and target.path not in request.preview
            and target.kind == "function"
        ):
            groups[target].append(caller)
    choices = []
    for target, callers in groups.items():
        if len(callers) != 2:
            continue
        a, b = sorted(callers, key=lambda r: r.start)
        if a.end < b.start and a != b:
            choices.append((a, b, target))
    return choices[0] if len(choices) == 1 else None


def _function(root: Node, row: _Declaration) -> Node | None:
    for fn in _nodes(root, *_FUNCTIONS):
        if (
            fn.start_point.row + 1 == row.start
            and fn.end_point.row + 1 == row.end
            and _child(fn, "name") == row.name
        ):
            return fn
    return None


def _arguments(fn: Node, target: str) -> tuple[list[str], str] | None:
    # Requiring a single use rules out a parameter or local rebinding.
    uses = [n for n in _nodes(fn, "identifier") if _text(n) == target]
    if len(uses) != 1:
        return None
    call = terms._invocation(uses[0])
    if not call or _child(call, "function") != target or terms._routine(call) != fn:
        return None
    args = _items(call.child_by_field_name("arguments"))
    if not 2 <= len(args) <= 8 or args[-1].type not in ("false", "true"):
        return None
    if any(a.type != "identifier" for a in args[:-1]):
        return None
    return [_text(a) for a in args[:-1]], args[-1].type


def _condition(node: Node, fn: Node) -> bool:
    """The parameter itself must select the branch, directly or by comparison."""
    parent = node.parent
    if parent and parent.type in ("binary_expression", "comparison_operator"):
        if len(parent.children) != 3 or _text(parent.children[1]) not in ("==", "!=", "===", "!=="):
            return False
        other = parent.children[2 if node == parent.children[0] else 0]
        if other.type not in (
            "true",
            "false",
            "member_expression",
            "attribute",
            "selector_expression",
        ):
            return False
        node = parent
    elif parent and parent.type in ("not_operator", "unary_expression"):
        if _text(parent.children[0]) not in ("!", "not"):
            return False
        node = parent
    while (outer := node.parent) and outer.type == "parenthesized_expression":
        node = outer
    if not outer or outer.type != "if_statement" or outer.child_by_field_name("condition") != node:
        return False
    # A returned call can take an inline callback that tests the captured flag.
    while outer and outer != fn:
        if outer.type in terms._ROUTINES:
            args = outer.parent
            if outer.type != "arrow_function" or not args or args.type != "arguments":
                return False
            call = args.parent
            if not call or not call.parent or call.parent.type != "return_statement":
                return False
        outer = outer.parent
    return outer == fn


def _last_flag(fn: Node, size: int) -> str:
    params = _items(fn.child_by_field_name("parameters"))
    if params and all(p.type == "parameter_declaration" for p in params):
        # In Go each name in a grouped declaration consumes one argument.
        names = [name for p in params for name in p.children_by_field_name("name")]
        if len(names) != size or _child(params[-1], "type") != "bool":
            return ""
        return _text(names[-1])
    if len(params) != size or any(
        p.type not in ("identifier", "typed_parameter", "required_parameter") for p in params
    ):
        return ""
    flag = re.fullmatch(r"(\w+)\s*:\s*bool(?:ean)?", _text(params[-1]))
    return flag[1] if flag else ""


def _used(fn: Node, size: int, query: str) -> bool:
    flag = _last_flag(fn, size)
    if not flag:
        return False
    # A phase word alone can match several unrelated flags.
    words = terms.terms(flag, _digest) - terms.terms("before after", _digest)
    if not words & terms.terms(query, _digest):
        return False
    body = fn.child_by_field_name("body")
    if not body:
        return False
    uses = [
        n
        for n in _nodes(body, "identifier", "shorthand_property_identifier_pattern")
        if _text(n) == flag
    ]
    return len(uses) == 1 and _condition(uses[0], fn)


def _verified_flag(
    source: str,
    other: str,
    first: _Declaration,
    second: _Declaration,
    target: _Declaration,
    query: str,
) -> bool:
    ext = first.path[first.path.rfind(".") :]
    if ext not in (".py", ".ts", ".go") or not target.path.endswith(ext):
        return False
    parser = _parser(ext)
    if not parser or len(source.encode()) + len(other.encode()) > _FILE_BYTES:
        return False
    try:
        origin = parser.parse(source.encode()).root_node
        destination = parser.parse(other.encode()).root_node
    except (ValueError, OverflowError):
        return False
    if any(root.has_error or root.descendant_count > 30_000 for root in (origin, destination)):
        return False
    a, b, c = _function(origin, first), _function(origin, second), _function(destination, target)
    if not a or not b or not c:
        return False
    left, right = _arguments(a, target.name), _arguments(b, target.name)
    return bool(
        left
        and right
        and left[0] == right[0]
        and left[1] != right[1]
        and _used(c, len(left[0]) + 1, query)
    )


def suggest(
    request: Assessment,
    head: str,
    observation: str,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> LinkedPair | None:
    plan = _stages(request, head)
    if not plan:
        return None
    first, second, target = plan
    docs = request.sources._passage_docs
    pair_docs = tuple(d for d in docs if d.path in (head, target.path))
    if (
        not _locations(request.query, (head, target.path))
        or any(d.type_only for d in pair_docs)
        or not terms.observed_names(pair_docs, observation, _digest)
        or len(request.sources.catalog._owners.get(target.name, ())) != 1
    ):
        return None
    checked = _verified((*request.preview, target.path), docs, texts, openings)
    if not checked or not _verified_flag(
        checked[head], checked[target.path], first, second, target, request.query
    ):
        return None
    return LinkedPair(head, target.path, "indexed_call")
