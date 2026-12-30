"""Compare verified preview files using their functions and short source lines."""

from __future__ import annotations

import ast
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from math import log1p
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

from loom import file_behaviors, file_field_comparison, file_stage_links
from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_candidate_lines import _verified
from loom.file_selection import (
    PreviewEvidence,
    _locations,
)
from loom.file_sources import _digest

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import _Declaration
    from loom.file_sources import SourceCatalog

# This is a reading aid. It preserves the order and membership of the preview.
_NAME = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$.]{0,63}")
_TEST = re.compile(r"(?:test(?:_|[A-Z])|Test[A-Z])")
_LINE_BYTES = 124


def _words(text: str) -> set[str]:
    return {word for word, _ in terms._tokens(text, {})}


class _Question(NamedTuple):
    weights: dict[str, float]
    left: set[str]
    right: set[str]

    def total(self, words: set[str]) -> float:
        return sum(self.weights[w] for w in sorted(words))

    def score(self, words: set[str]) -> float:
        # A passage explaining two actions earns the weight of the weaker one again.
        return self.total(words) + min(
            self.total(words & self.left), self.total(words & self.right)
        )


def _question(query: str, sources: SourceCatalog) -> _Question | None:
    parts = passages.questions(query, preview_only=True)
    if not parts or any(
        not passages._ASK.match(part) or passages._SCOPE.search(part) for part in parts[1:]
    ):
        return None
    return weigh(parts, sources, placeholders=terms._placeholders(query))


def weigh(
    parts: tuple[str, str, str], sources: SourceCatalog, *, placeholders: set[str] | None = None
) -> _Question | None:
    if placeholders:
        # The two questions can name one placeholder each.
        observed, left, right = (terms._query_words(part, placeholders) for part in parts)
        if not left - right or not right - left:
            left.update(placeholders.intersection(terms._PLACEHOLDER.findall(parts[1])))
            right.update(placeholders.intersection(terms._PLACEHOLDER.findall(parts[2])))
    else:
        observed, left, right = map(_words, parts)
    if not left - right or not right - left:
        return None
    docs = sources._passage_docs
    weights = {}
    for word in observed | left | right:
        key = _digest(word)
        frequency = sum(key in d.positions for d in docs)
        weight = log1p((len(docs) + 0.5) / (frequency + 0.5))
        weights[word] = weight if word in left or word in right else weight * 0.6
    return _Question(weights, left - right, right - left)


class _Line(NamedTuple):
    number: int
    size: int
    words: set[str]
    comment: bool


def _matches(lines: list[str], question: _Question, doc: terms.Document) -> list[_Line]:
    # Only split tokens in sections containing a term from the question.
    ends = doc.layout.ends
    sections = {
        bisect_right(ends, position)
        for word in question.weights
        for position in doc.positions.get(_digest(word), ())
    }
    result = []
    width = passages.SECTION_LINES
    memo: dict[str, terms._Spelling] = {}
    for section in sorted(sections):
        for i in range(section * width, min((section + 1) * width, len(lines))):
            if len(lines[i]) > terms._MAX_LINE:
                continue
            line = lines[i].strip()
            size = len(line.encode())
            if not 3 <= size <= 240 or not line.replace("\t", "").isprintable():
                continue
            hits = {word for word, _ in terms._tokens(line, memo) if word in question.weights}
            if hits:
                # Explanatory text in a function can carry the terms a user
                # sees in a message, even when none are variable names.
                result.append(
                    _Line(
                        i + 1, size, hits, line.startswith(("# ", "//", "/*", "* ", "'''", '"""'))
                    )
                )
    return result


class _Function(NamedTuple):
    name: str
    start: int
    end: int
    weight: float
    words: set[str]


_Key = tuple[str, int, int]


class _Group(NamedTuple):
    owners: set[_Key]
    lines: list[_Line]


class _Syntax(NamedTuple):
    functions: set[_Key]
    docstrings: bytes = b""
    root: Node | None = None


def _python_syntax(text: str, lines: list[str]) -> _Syntax:
    if re.search(r"\r(?!\n)", text):
        return _Syntax(set())
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return _Syntax(set())
    spans = set()
    # A docstring can span several sections. Use its actual statement boundary
    # and keep a line shared with a definition or another statement.
    prose = bytearray(len(lines) + 1)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno:
            spans.add((node.name, node.lineno, node.end_lineno))
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if ast.get_docstring(node, clean=False) is None:
            continue
        stmt = node.body[0]
        if not stmt.end_lineno:
            continue
        first, last = stmt.lineno, stmt.end_lineno
        if lines[first - 1].encode()[: stmt.col_offset].strip():
            first += 1
        if len(node.body) > 1 and node.body[1].lineno == last:
            last -= 1
        if first <= last:
            prose[first : last + 1] = b"\x01" * (last - first + 1)
    return _Syntax(spans, bytes(prose))


def _syntax(path: str, text: str, lines: list[str]) -> _Syntax:
    """An opening checks the file, but cannot distinguish a method from a parameter."""
    extension = PurePosixPath(path).suffix
    if extension == ".py":
        return _python_syntax(text, lines)
    if extension == ".js":
        root = file_field_comparison._parse(text, go=False)
    else:
        parser = (
            file_stage_links._parser() if extension == ".rs" else file_behaviors._parser(extension)
        )
        if not parser:
            return _Syntax(set())
        try:
            root = parser.parse(text.encode()).root_node
        except (ValueError, OverflowError):
            return _Syntax(set())
    if not root or root.has_error:
        return _Syntax(set())
    return _Syntax(_functions(root), root=root)


def _encloses(node: Node, owner: Node) -> bool:
    return node.start_byte <= owner.start_byte and owner.end_byte <= node.end_byte


def _functions(root: Node, owner: Node | None = None) -> set[_Key]:
    result: set[_Key] = set()
    pending = [root]
    while pending:
        node = pending.pop()
        if owner and not _encloses(node, owner):
            continue
        if node.type in file_behaviors._METHODS or node.type == "function_item":
            name = node.child_by_field_name("name")
            if name and name.text and node.child_by_field_name("body"):
                result.add((name.text.decode(), node.start_point.row + 1, node.end_point.row + 1))
        else:
            pending.extend(node.named_children)
    return result


def _rank(
    rows: Iterable[_Declaration],
    lines: list[str],
    hits: list[_Line],
    question: _Question,
    declarations: set[_Key],
    group: _Group | None,
) -> list[_Function]:
    numbers = [hit.number for hit in hits]
    functions = []
    # Deeply nested or overlapping declarations must not rescan a file per row.
    budget = 4 * len(lines)
    for row in sorted(rows, key=lambda r: (r.start, r.end, r.name)):
        key = row.name, row.start, row.end
        extra = group.lines if group and key in group.owners else []
        if (
            row.kind not in ("function", "method")
            or not (1 <= row.start <= row.end <= len(lines))
            or not _NAME.fullmatch(row.name)
            or _TEST.match(row.name)
            or (not extra and (len(row.name) == 1 or key not in declarations))
        ):
            continue
        start, end = row.start, row.end
        lo, hi = bisect_left(numbers, start), bisect_right(numbers, end)
        if lo == hi and not extra:
            continue
        budget -= hi - lo + len(extra)
        if budget < 0:
            return []
        if start > 1 and lines[start - 2][: terms._MAX_LINE].strip() == "#[test]":
            continue
        matched: set[str] = set()
        code: set[str] = set()
        for hit in hits[lo:hi] + extra:
            matched.update(hit.words)
            if not hit.comment:
                code.update(hit.words)
        name = _words(row.name).intersection(question.weights)
        weight = 0.4 * question.score(matched) + 0.6 * question.score(code) + question.score(name)
        functions.append(
            _Function(row.name, start, end, weight / (1 + 0.12 * log1p(end - start)), matched)
        )
    return functions


def _names(functions: list[_Function], question: _Question) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()

    def value(fn: _Function) -> float:
        added = question.total(fn.words - seen) / question.total(fn.words)
        return fn.weight * (0.25 + 0.75 * added)

    while len(names) < 3 and (rest := [fn for fn in functions if fn.name not in names]):
        best = max(rest, key=value)
        names.append(best.name)
        seen.update(best.words)
    return tuple(names)


def _lines(hits: list[_Line], question: _Question, lead: _Function | None) -> tuple[int, ...]:
    seen: set[str] = set()
    numbers: list[int] = []
    left = _LINE_BYTES

    def value(hit: _Line) -> float:
        weight = question.score(hit.words - seen) + 0.125 * question.score(hit.words)
        if lead and lead.start <= hit.number <= lead.end:
            weight *= 2
        if hit.comment:
            weight *= 0.66
        return weight / (1 + hit.size / 125)

    while len(numbers) < 3 and (
        rest := [h for h in hits if h.number not in numbers and h.size <= left]
    ):
        best = max(rest, key=value)
        numbers.append(best.number)
        seen.update(best.words)
        left -= best.size
    return tuple(sorted(numbers))


def _bindings(root: Node, owner: Node) -> set[_Key]:
    """Match the indexed span of a named top-level arrow or function expression."""
    result = set()
    for statement in root.named_children:
        declaration = statement.child_by_field_name("declaration") or statement
        if declaration.type not in ("lexical_declaration", "variable_declaration"):
            continue
        items = [c for c in declaration.named_children if c.type == "variable_declarator"]
        for item in items:
            name = item.child_by_field_name("name")
            value = item.child_by_field_name("value")
            if (
                name
                and name.type == "identifier"
                and name.text
                and value
                and value.type in ("arrow_function", "function_expression")
                and _encloses(value, owner)
                and value.child_by_field_name("body")
            ):
                span = statement if len(items) == 1 else item
                result.add((name.text.decode(), span.start_point.row + 1, span.end_point.row + 1))
    return result


def _substitutions(
    path: str, text: str, lines: list[str], syntax: _Syntax, names: set[str]
) -> _Group | None:
    if not names or not (syntax.functions or syntax.root) or "$" not in text:
        return None
    root = syntax.root or terms._root(path, text.encode())
    owner, group = terms._placeholder_group(root, lines, names)
    if not owner:
        return None
    hits = [_Line(i + 1, len(lines[i].strip().encode()), names, False) for i in group]
    if sum(h.size for h in hits) > _LINE_BYTES:
        return None
    if syntax.root:
        # Separate functions can occupy the same line.
        owners = _functions(syntax.root, owner) | _bindings(syntax.root, owner)
    else:
        owners = {k for k in syntax.functions if k[1] <= hits[0].number and hits[-1].number <= k[2]}
    return _Group(owners, hits) if owners else None


def _with_placeholders(
    lines: list[str], group: list[_Line], original: tuple[int, ...]
) -> tuple[int, ...]:
    selected = [h.number for h in group]
    left = _LINE_BYTES - sum(h.size for h in group)
    for n in original:
        size = len(lines[n - 1].strip().encode())
        if len(selected) < 3 and n not in selected and size <= left:
            selected.append(n)
            left -= size
    return tuple(sorted(selected))


def suggest(
    query: str,
    sources: SourceCatalog,
    texts: Mapping[str, str],
    paths: tuple[str, ...],
    openings: dict[str, dict[str, object]],
) -> tuple[PreviewEvidence, ...]:
    if len(paths) < 2 or not _locations(query, paths):
        return ()
    question = _question(query, sources)
    if not question:
        return ()
    checked = _verified(paths, sources._passage_docs, texts, openings)
    if not checked:
        return ()
    result = []
    placeholders = terms._placeholders(query)
    # When one question consists solely of placeholders, its evidence is mandatory.
    needs_group = bool(placeholders & (question.left | question.right))
    question.weights.update(dict.fromkeys(placeholders, 1.0))
    by_path = {d.path: d for d in sources._passage_docs}
    for path in paths:
        lines = checked[path].split("\n")
        hits = _matches(lines, question, by_path[path])
        rows = (
            r
            for group in sources.catalog._owners.values()
            for r in group
            if r.path == path and r not in sources.catalog._contracts
        )
        inspect = hits or (placeholders and "$" in checked[path])
        syntax = _syntax(path, checked[path], lines) if inspect else _Syntax(set())
        group = _substitutions(path, checked[path], lines, syntax, placeholders)
        if syntax.docstrings:
            hits = [
                h._replace(
                    comment=bool(syntax.docstrings[h.number])
                    or lines[h.number - 1].lstrip().startswith("#")
                )
                for h in hits
            ]
        functions = (
            _rank(rows, lines, hits, question, syntax.functions, group) if hits or group else []
        )
        if syntax.docstrings:
            hits = [h for h in hits if not h.comment and h.size <= _LINE_BYTES] or hits
        lead = max(functions, key=lambda f: f.weight, default=None)
        numbers = _lines(hits, question, lead)
        if group and any((f.name, f.start, f.end) in group.owners for f in functions):
            needs_group = False
            numbers = _with_placeholders(lines, group.lines, numbers)
        result.append(PreviewEvidence(path, _names(functions, question), numbers))
    return tuple(result) if not needs_group and any(r.names for r in result) else ()
