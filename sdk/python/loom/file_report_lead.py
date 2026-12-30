"""Confirm a leading search hit against a matching implementation window."""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import file_passage_terms as terms
from loom import file_passages as passages

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_Digest = Callable[[str], bytes]


class Lead(NamedTuple):
    row: _Declaration
    parts: tuple[str, str, str]
    opening: tuple[bytes, ...]


def candidate(
    catalog: FileCatalog, parts: tuple[str, str, str], preview: Mapping[str, Any], digest: _Digest
) -> Lead | None:
    from loom.file_declaration_evidence import can_verify
    from loom.file_preview_lines import _display_files

    files = _display_files(catalog.namespace, preview, catalog.commit, org=catalog.org)
    if len(files) < 2:
        return None
    row = preview["results"][0]
    if (
        catalog._links_omitted
        or not catalog._links
        or not can_verify(catalog)
        or row.get("kind") != "function"
        or row.get("via") != "both"
        or row["path"] not in files
    ):
        return None
    key = files[row["path"]].rsplit(".", 1)[-1]
    owners = catalog._owners.get(key, ())
    if len(owners) != 1:
        return None
    owner = owners[0]
    if (
        owner.qualified.count("::") != 1
        or owner.tier != "treesitter"
        or owner.kind != "function"
        or owner.qualified.replace("::", ".") != files[row["path"]]
        or (owner.path, owner.start, owner.end) != (row["path"], row["start_line"], row["end_line"])
    ):
        return None
    observed = terms.terms(parts[0], digest)
    name = terms.terms(key, digest)
    if len(name) < 2 or not name <= observed:
        return None
    for other in catalog._owners:
        if other != key and len(words := terms.terms(other, digest)) >= 2 and words <= observed:
            return None
    opening = row["body"]
    if not opening.endswith("\n") or not opening.startswith(f"{owner.start}\t"):
        return None
    return Lead(owner, parts, tuple(digest(line) for line in opening[:-1].split("\n")))


class Body(NamedTuple):
    first: int
    calls: tuple[tuple[frozenset[bytes], int], ...]
    guards: tuple[tuple[frozenset[bytes], int, int], ...]
    writes: tuple[tuple[bytes, int], ...]
    opening: tuple[bytes, ...]


def body(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str], digest: _Digest
) -> Body | None:
    """Keep call, condition and write positions within a single routine."""
    # Do not walk a function that cannot hold a complete section.
    if (
        fn.decorator_list
        or not fn.end_lineno
        or fn.end_lineno > len(lines)
        or fn.end_lineno - fn.lineno < passages.SECTION_LINES - 1
        or len(terms.terms(fn.name, digest)) < 2
    ):
        return None
    stmts = fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body
    if not stmts or fn.end_lineno - stmts[0].lineno > 256:
        return None
    calls: list[tuple[frozenset[bytes], int]] = []
    guards: list[tuple[frozenset[bytes], int, int]] = []
    writes: list[tuple[bytes, int]] = []
    setter = digest("setattr")
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return None
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                return None
            if isinstance(node, ast.If) and isinstance(node.test, (ast.Name, ast.Attribute)):
                condition = node.test.id if isinstance(node.test, ast.Name) else node.test.attr
                if last := node.body[-1].end_lineno:
                    guards.append((frozenset(terms.terms(condition, digest)), node.lineno, last))
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                writes.extend((word, node.lineno) for word in terms.terms(node.attr, digest))
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                words = terms.terms(name, digest)
                if len(words) >= 2:
                    calls.append((frozenset(words), node.func.lineno))
                if (
                    setter in words
                    and len(node.args) == 3
                    and isinstance(node.args[0], ast.Name)
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    writes.extend((w, node.lineno) for w in terms.terms(node.args[0].id, digest))
            if len(calls) + len(guards) + len(writes) > 128:
                return None
    # The preview contains at most three numbered lines. Store no source text.
    opening = tuple(digest(f"{n}\t{lines[n - 1]}") for n in range(fn.lineno, fn.lineno + 3))
    return Body(stmts[0].lineno, tuple(calls), tuple(guards), tuple(writes), opening)


class _Window(NamedTuple):
    evidence: set[bytes]
    code: set[bytes]
    lines: range


def _in_window(doc: terms.Document, start: int, end: int, words: set[bytes]) -> _Window:
    ends = doc.layout.ends
    lo = ends[start - 1] if start else 0
    hi = ends[end]
    code = set()
    evidence = set()
    for word in words:
        indices = doc.positions.get(word, ())
        left, right = bisect_left(indices, lo), bisect_left(indices, hi)
        for i in range(left, right):
            kind = doc.layout.code[indices[i]]
            if doc.header and doc.header[indices[i]]:
                continue
            if kind == 1:
                code.add(word)
            if kind in (0, 1):
                evidence.add(word)
    width = passages.SECTION_LINES
    return _Window(evidence, code, range(start * width + 1, (end + 1) * width + 1))


_CAUSE = re.compile(r"(.+?)\s+(?:trigger|cause|prompt|require)s?\s+(?:another\s+)?(.+)", re.I)
_WRITE = re.compile(r"\b(?:set|write|update|change|modify|replace|assign)\b", re.I)


def _explains(part: str, words: set[bytes], window: _Window, facts: Body, digest: _Digest) -> bool:
    code = words & window.code
    if effect := _CAUSE.fullmatch(part):
        condition = terms.terms(effect[1], digest) & words
        action = terms.terms(effect[2], digest) & words
        return bool(condition and action) and any(
            start in window.lines
            and condition <= guard
            and any(
                start < line <= end and line in window.lines and action <= call
                for call, line in facts.calls
            )
            for guard, start, end in facts.guards
        )
    if write := _WRITE.search(part):
        target = terms.terms(part[write.end() :], digest) & code
        return any(w in target and line in window.lines for w, line in facts.writes)
    if actor := passages.actor_prefix(part):
        verb, _, obj = part.partition(actor)[2].strip().partition(" ")
        operation = terms.terms(verb, digest) & code
        target = terms.terms(re.sub(r"\b(?:own|another|same)\b", "", obj, flags=re.I), digest)
        return (
            terms.terms(actor, digest) <= window.evidence
            and target & words <= code
            and any(operation & call and line in window.lines for call, line in facts.calls)
        )
    # Two nouns alone do not distinguish different actions on the same object.
    return words <= window.evidence and len(code) >= 2


def supports(lead: Lead, doc: terms.Document, facts: Body, digest: _Digest) -> bool:
    """Both operations need distinct terms next to code that repeats the name."""
    row, (observation, a, b), opening = lead
    if opening != facts.opening[: len(opening)] or not terms.observed_names(
        (doc,), observation, digest
    ):
        return False
    width = passages.SECTION_LINES
    name = terms.terms(row.name, digest)
    observed = terms.terms(observation, digest)
    left, right = (passages.action_text(part) for part in (a, b))
    p, q = (terms.terms(part, digest) for part in (left, right))
    groups = ((left, p - q - name), (right, q - p - name))
    if any(len(words) < 2 for _, words in groups):
        return False
    stop = min(row.end // width, len(doc.layout.ends))
    for i in range((facts.first + width - 2) // width, stop):
        j = min(i + 1, stop - 1)
        if not any(doc.active[i : j + 1]):
            continue
        window = _in_window(doc, i, j, p | q | name)
        if not name <= window.code:
            continue
        if all(
            len(words & window.evidence) >= 2
            and (words & window.evidence) - observed
            and _explains(part, words, window, facts, digest)
            for part, words in groups
        ):
            return True
    return False
