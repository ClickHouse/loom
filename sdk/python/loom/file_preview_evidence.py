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
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    PreviewEvidence,
    _locations,
    _requested_count,
)
from loom.file_sources import _digest

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration
    from loom.file_sources import SourceCatalog

# This is a reading aid. It preserves the order and membership of the preview.
_NAME = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$.]{1,63}")
_TEST = re.compile(r"(?:test(?:_|[A-Z])|Test[A-Z])")
_OUTPUT_SCOPE = re.compile(
    r"\b(?:please|kindly|hide|suppress|redact|conceal|withhold|exclude|omit|"
    r"output|display|reveal|print|line numbers?|snippets?|symbols?|"
    r"(?:function|method) names?|(?:just|only) (?:the )?(?:lines?|names?|locations?)|"
    r"(?:lines?|names?|locations?) only)\b",
    re.I,
)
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
    if (
        query.count("?") != 2
        or not query.endswith("?")
        or _OUTPUT_SCOPE.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ONE_LOCATION.search(query)
        or _requested_count(query)
        or passages._SEARCH_SCOPE.search(query)
        or passages._limited(query)
    ):
        return None
    before, after = query[:-1].split("?")
    context, _, first = before.rpartition(". ")
    first, second = first.strip(), after.strip()
    # A negative observation can report a symptom. Leave imperatives
    # such as "don't" and "do not" intact for the scope check.
    report = re.sub(r"\b(does|did)n['’]t\b", r"\1", context, flags=re.I)
    if (
        not context
        or re.search(r"[.;!](?=\s|$)", context)
        or not passages._observed(report)
        or any(
            not passages._ASK.match(part)
            or len(part.split()) < 3
            or passages._DIRECTIVE.search(part)
            or passages._SCOPE.search(part)
            or passages._DIFFERENT_REQUEST.search(part)
            for part in (first, second)
        )
    ):
        return None
    observed, left, right = map(_words, (context, first, second))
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


class _Syntax(NamedTuple):
    functions: set[tuple[str, int, int]]
    docstrings: bytes = b""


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
        if not stmt.end_lineno or stmt.end_col_offset is None:
            continue
        first, last = stmt.lineno, stmt.end_lineno
        if lines[first - 1].encode()[: stmt.col_offset].strip():
            first += 1
        after = lines[last - 1].encode()[stmt.end_col_offset :].strip()
        if after and not after.startswith(b"#"):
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
    result: set[tuple[str, int, int]] = set()
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type in file_behaviors._METHODS or node.type == "function_item":
            name = node.child_by_field_name("name")
            if name and name.text and node.child_by_field_name("body"):
                result.add((name.text.decode(), node.start_point.row + 1, node.end_point.row + 1))
        else:
            pending.extend(node.named_children)
    return _Syntax(result)


def _rank(
    rows: Iterable[_Declaration],
    lines: list[str],
    hits: list[_Line],
    question: _Question,
    declarations: set[tuple[str, int, int]],
) -> list[_Function]:
    numbers = [hit.number for hit in hits]
    functions = []
    # Deeply nested or overlapping declarations must not rescan a file per row.
    budget = 4 * len(lines)
    for row in sorted(rows, key=lambda r: (r.start, r.end, r.name)):
        if (
            row.kind not in ("function", "method")
            or not (1 <= row.start <= row.end <= len(lines))
            or not _NAME.fullmatch(row.name)
            or _TEST.match(row.name)
            or (row.name, row.start, row.end) not in declarations
        ):
            continue
        start, end = row.start, row.end
        lo, hi = bisect_left(numbers, start), bisect_right(numbers, end)
        if lo == hi:
            continue
        budget -= hi - lo
        if budget < 0:
            return []
        if start > 1 and lines[start - 2][: terms._MAX_LINE].strip() == "#[test]":
            continue
        matched: set[str] = set()
        code: set[str] = set()
        for hit in hits[lo:hi]:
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
        syntax = _syntax(path, checked[path], lines) if hits else _Syntax(set())
        if syntax.docstrings:
            hits = [
                h._replace(
                    comment=bool(syntax.docstrings[h.number])
                    or lines[h.number - 1].lstrip().startswith("#")
                )
                for h in hits
            ]
        functions = _rank(rows, lines, hits, question, syntax.functions) if hits else []
        if syntax.docstrings:
            hits = [h for h in hits if not h.comment and h.size <= _LINE_BYTES] or hits
        lead = max(functions, key=lambda f: f.weight, default=None)
        result.append(
            PreviewEvidence(path, _names(functions, question), _lines(hits, question, lead))
        )
    return tuple(result) if any(r.names for r in result) else ()
