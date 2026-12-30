"""Use a leading test to compare implementation code with quoted messages."""

from __future__ import annotations

import ast
import re
from bisect import bisect_right
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from loom import file_behaviors, file_field_comparison, file_passage_links, file_preview_evidence
from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_candidate_lines import _lines, _test_matches, _vector_head, _verified
from loom.file_intent import _REFERENCE
from loom.file_linked_preview import Assessment
from loom.file_passages import Match
from loom.file_selection import (
    _GO_FUNCTION,
    _GO_METHOD,
    _GO_SIGNATURE,
    _file_match,
    _function_names,
    _locations,
)
from loom.file_sources import _claimed, _digest
from loom.pointers import _TEST_PATH

if TYPE_CHECKING:
    from tree_sitter import Node


def _sibling(request: Assessment, test: str) -> str:
    sources = request.sources
    code = terms.ranked(sources._passage_docs, (request.query,), _digest, code_only=True)
    # The sibling must lead both visible files in code and be one of
    # the two strongest implementations before considering the test name.
    siblings = [
        m
        for m in code[:2]
        if m.local >= 2
        and m.path not in request.preview
        and PurePosixPath(m.path).parent == PurePosixPath(test).parent
        and _test_matches(m.path, (test,), sources.catalog)
    ]
    if len(siblings) != 1:
        return ""
    hit = siblings[0]
    if any(
        (m.path in request.preview and m.score >= hit.score)
        or (m.path != hit.path and m.score == hit.score)
        for m in code
    ):
        return ""
    return hit.path


def _action_words(part: str, evidence: frozenset[bytes]) -> set[bytes]:
    action = passages.action_text(part)
    direct = terms.terms(action, _digest) & evidence
    if not _REFERENCE.match(action) or not part.lower().startswith("if "):
        return direct
    # A choice such as "which one takes priority" refers to the two
    # alternatives in the condition. Both need independent evidence.
    choices = re.split(r"\s+(?:and|or)\s+", part.partition(",")[0], flags=re.I)
    if len(choices) != 2:
        return set()
    left, right = (terms.terms(choice, _digest) & evidence for choice in choices)
    return left | right | direct if left - right and right - left else set()


def _support(
    doc: terms.Document, name: str, parts: tuple[str, str, str]
) -> tuple[Match, frozenset[bytes]] | None:
    # The test name points to a passage. Only code in that passage can
    # connect both questions to the implementation.
    ranked = terms.ranked((doc,), (name,), _digest, code_only=True)
    if not ranked or not ranked[0].windows or doc.type_only:
        return None
    match = ranked[0]
    peak = max(match.windows, key=match.windows.__getitem__)
    left, right = (_action_words(part, match.code_terms) for part in parts[1:])
    if (
        not any(doc.active[peak : peak + 2])
        or not left
        or not right
        or not (left ^ right) - terms.terms(parts[0], _digest)
        or not terms.observed_names((doc,), parts[0], _digest)
    ):
        return None
    return match, frozenset(left | right)


_Owner = tuple[str, int, int]
_GO_GROUPED = re.compile(r"func[ \t]+" + _GO_SIGNATURE + r"\([\w \t,.*\[\]]+\)[ \t]*\{", re.ASCII)


def _python_owners(text: str) -> set[_Owner]:
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return set()
    # Visit disjoint module functions and direct methods only. A nested
    # routine cannot qualify independently through another catalog row.
    items = list(module.body)
    for stmt in module.body:
        if isinstance(stmt, ast.ClassDef):
            items.extend(stmt.body)
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.comprehension)
    return {
        (fn.name, fn.lineno, fn.end_lineno)
        for fn in items
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        and fn.end_lineno
        and not any(isinstance(n, nested) for stmt in fn.body for n in ast.walk(stmt))
    }


def _go_blocks(path: str, text: str) -> set[tuple[int, int]]:
    # The shared scanner treats use as an import keyword. It can be a Go
    # variable, so use the literal mask and check scope tokens independently.
    regions = file_passage_links._Regions(text)
    for _ in file_passage_links._words(path, text, regions):
        pass
    blocks = set()
    first = depth = 0
    for token in re.finditer(r"[{}]|\b(?:func|struct|interface)\b", text):
        if regions.mask[token.start()] != 1:
            continue
        if token[0] == "{":
            if not depth:
                first = bisect_right(regions.starts, token.start())
            depth += 1
        elif token[0] == "}":
            if not depth:
                return set()
            depth -= 1
            if not depth and first:
                blocks.add((first, bisect_right(regions.starts, token.start())))
        else:
            first = 0  # A nested signature disqualifies its enclosing block.
    return set() if depth else blocks


def _go_owners(path: str, text: str, lines: list[str], rows: set[_Owner]) -> set[_Owner]:
    blocks = _go_blocks(path, text)
    result = set()
    for name, first, last in rows:
        if (first, last) not in blocks or len(lines[first - 1]) > terms._MAX_LINE:
            continue
        line = lines[first - 1].strip()
        signature = (
            _GO_FUNCTION.fullmatch(line)
            or _GO_METHOD.fullmatch(line)
            or _GO_GROUPED.fullmatch(line)
        )
        if signature and signature.groups()[-1] == name and lines[last - 1].strip() == "}":
            result.add((name, first, last))
    return result


def _mask_prose(node: Node, lines: list[str], masks: dict[int, bytearray]) -> None:
    # JSX text and an expression can share a line. Keep the parser's byte
    # offsets so that a multibyte label cannot hide part of the expression.
    start, end = node.start_point, node.end_point
    for i in range(start.row, end.row + 1):
        if i not in masks:
            masks[i] = bytearray(len(lines[i].encode()))
        mask = masks[i]
        left = start.column if i == start.row else 0
        right = end.column if i == end.row else len(mask)
        mask[left:right] = b"\x01" * (right - left)


_NESTED = terms._ROUTINES | {
    "class_body",
    "formal_parameters",
    "parameter_list",
    "struct_type",
    "interface_type",
    "interface_declaration",
    "type_alias_declaration",
}
_PROSE = {
    "comment",
    "jsx_text",
    "html_character_reference",
    "string",
    "string_fragment",
    "escape_sequence",
    "regex",
    "interpreted_string_literal",
    "raw_string_literal",
    "rune_literal",
}


def _direct_body(body: Node, lines: list[str], prose: dict[int, bytearray] | None) -> bool:
    # A quote in JSX text can upset the lexical mask on later lines.
    # Include comment nodes, even though the grammar treats them as extras.
    pending = [body]
    while pending:
        node = pending.pop()
        if node.type in _NESTED:
            return False
        if node.type in _PROSE:
            if prose is not None:
                _mask_prose(node, lines, prose)
        else:
            # A template contains both string fragments and expressions.
            pending.extend(node.named_children)
    return True


def _braced_owners(
    path: str,
    text: str,
    lines: list[str],
    rows: set[_Owner],
    prose: dict[int, bytearray] | None = None,
) -> set[_Owner]:
    suffix = PurePosixPath(path).suffix
    if suffix in (".js", ".mjs", ".cjs"):
        root = file_field_comparison._parse(text, go=False)
    elif suffix == ".go" or suffix in terms._TYPESCRIPT:
        parser = file_behaviors._parser(".go" if suffix == ".go" else ".ts")
        if not parser:
            return _go_owners(path, text, lines, rows) if suffix == ".go" else set()
        try:
            root = parser.parse(text.encode()).root_node
        except (ValueError, OverflowError):
            return set()
    else:
        return set()
    if not root or root.has_error or root.descendant_count > 30_000:
        return set()
    result = set()
    for item in root.named_children:
        fn = item.child_by_field_name("declaration") or item
        if fn.type not in ("function_declaration", "method_declaration"):
            continue
        name = fn.child_by_field_name("name")
        body = fn.child_by_field_name("body")
        if not name or not name.text or not body or body.start_point.row != fn.start_point.row:
            continue
        first, last = fn.start_point.row + 1, fn.end_point.row + 1
        owner = name.text.decode(), first, last
        if owner not in rows or not lines[first - 1].rstrip().endswith("{"):
            continue
        if _direct_body(body, lines, prose):
            result.add(owner)
    return result


def _bodies(
    request: Assessment,
    doc: terms.Document,
    text: str,
    lines: list[str],
    prose: dict[int, bytearray],
) -> tuple[range, ...]:
    catalog = request.sources.catalog
    rows = {
        (row.name, row.start, row.end)
        for group in catalog._owners.values()
        for row in group
        if row.path == doc.path
        and row.kind in ("function", "method")
        and row not in catalog._contracts
        and 1 <= row.start < row.end <= len(lines)
    }
    if not rows:
        return ()
    python = doc.path.endswith(".py")
    if python:
        owners = _python_owners(text) if doc.header else set()
    else:
        owners = _braced_owners(doc.path, text, lines, rows, prose)
    # An adjacent declaration can start on the closing brace's line.
    return tuple(range(start + 1, end + 1 if python else end) for _, start, end in rows & owners)


def suggest(
    request: Assessment,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    query, sources, preview = request.query, request.sources, request.preview
    if len(openings) != 3 or len(preview) != 2:
        return ()
    path, _ = _vector_head(openings)
    if not _TEST_PATH.search(path):
        return ()
    test = openings[path]
    parts = passages.questions(query)
    if (
        not parts
        or test.get("tier") == "overlay"
        or len(test["symbol"]) > 2048
        or not (names := _function_names(test))
        or not file_preview_evidence._TEST.match(names[1])
        or _file_match(query, preview)
        or _claimed(query, sources.catalog)
        or request.pair
    ):
        return ()
    visible = {m.path: m for m in request.matches if m.path in preview}
    if len(visible) != 2 or any(m.local or not m.literals for m in visible.values()):
        return ()
    sibling = _sibling(request, path)
    if not sibling or not _locations(query, (sibling, *preview)):
        return ()
    docs = sources._passage_docs
    doc = next(d for d in docs if d.path == sibling)
    support = _support(doc, names[1], parts)
    question = file_preview_evidence.weigh(parts, sources)
    if not support or not question:
        return ()
    match, words = support
    checked = _verified((sibling, *preview), docs, texts, openings)
    if not checked:
        return ()
    weights = {w: v for w, v in question.weights.items() if _digest(w) in words}
    # Each term used to support the match must fit in the displayed code.
    if len(weights) != len(words):
        return ()
    if "\r" in checked[sibling].replace("\r\n", ""):
        return ()
    lines = checked[sibling].split("\n")
    prose: dict[int, bytearray] = {}
    bodies = _bodies(request, doc, checked[sibling], lines, prose)
    numbers = _lines(match, lines, weights, doc, require_all=True, bodies=bodies, prose=prose)
    if not numbers:
        return ()
    result = [(sibling, numbers)]
    for p in preview:
        numbers = _lines(visible[p], checked[p].split("\n"), question.weights)
        if not numbers:
            return ()
        result.append((p, numbers))
    return tuple(result)
