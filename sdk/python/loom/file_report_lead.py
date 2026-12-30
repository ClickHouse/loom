"""Confirm a leading search hit against a matching implementation window."""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_subjects import named_import
from loom.file_validators import _bindings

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


def _name_words(value: str, digest: _Digest) -> tuple[bytes, ...]:
    # A property named "type" or "value" is significant even if the
    # same word would be too common to rank a passage.
    return tuple(digest(terms._base(token.lower())) for token in terms._PART.findall(value))


_Site = tuple[int, int, int | None, int | None]


def _site(node: ast.stmt | ast.expr) -> _Site:
    # Two calls can share a line. Chained calls also share a start column.
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


class _Write(NamedTuple):
    owner: tuple[bytes, ...]
    attribute: tuple[bytes, ...]
    site: _Site


def setter_names(
    modules: Mapping[str, ast.Module], sources: Mapping[str, str]
) -> dict[str, set[str]]:
    """Recognize a builtin or one direct import of a verified setter alias."""
    bindings = {p: _bindings(t, namespace_only=True) for p, t in modules.items()}
    aliases = []
    for path, tree in modules.items():
        bound = bindings[path]
        if bound["object"] or bound["*"]:
            continue
        for node in tree.body:
            match node:
                case ast.Assign(
                    [ast.Name(name)], ast.Attribute(ast.Name("object"), "__setattr__")
                ) if bound[name] == 1:
                    aliases.append((path, name))
    result = {}
    for path, tree in modules.items():
        bound = bindings[path]
        names = set() if bound["setattr"] or bound["*"] else {"setattr"}
        if not bound["*"] and len(aliases) <= 16:
            for origin, name in aliases:
                if bound[name] == 1 and (
                    origin == path or named_import(tree, path, origin, name, sources)
                ):
                    names.add(name)
        result[path] = names
    return result


def _write(
    node: ast.Assign | ast.AugAssign | ast.AnnAssign | ast.Call, digest: _Digest, setters: set[str]
) -> _Write | None:
    # An annotation without a value also gives its attribute a Store context.
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and node.value is not None:
        target = node.target
    else:
        target = None
    if isinstance(target, ast.Attribute):
        owner, attribute = target.value, target.attr
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in setters
        and len(node.args) == 3
        and not node.keywords
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
        and node.args[1].value.isidentifier()
    ):
        owner, attribute = node.args[0], node.args[1].value
    else:
        return None
    if not isinstance(owner, (ast.Name, ast.Attribute)):
        return None
    receiver = owner.id if isinstance(owner, ast.Name) else owner.attr
    if len(receiver) + len(attribute) > 128:
        return None
    write = _Write(_name_words(receiver, digest), _name_words(attribute, digest), _site(node))
    return write if write.owner and write.attribute else None


class _Adjustment(NamedTuple):
    fields: frozenset[bytes]
    start: int
    site: _Site


def _adjustment(node: ast.If, digest: _Digest) -> _Adjustment | None:
    # Keep the condition and arithmetic operand together on the same object.
    match node.test, node.body:
        case ast.Attribute(ast.Name(owner), guard), [
            ast.AugAssign(_, ast.Add() | ast.Sub(), ast.Attribute(ast.Name(source), field)) as step
        ] if owner == source:
            fields = terms.terms(guard, digest) | terms.terms(field, digest)
            return _Adjustment(frozenset(fields), node.lineno, _site(step))
    return None


class Body(NamedTuple):
    first: int
    last: int
    prefix: int
    suffix: int
    controls: frozenset[int]
    calls: tuple[tuple[frozenset[bytes], _Site], ...]
    guards: tuple[tuple[frozenset[bytes], int, int], ...]
    adjustments: tuple[_Adjustment, ...]
    writes: tuple[_Write, ...]
    opening: tuple[bytes, ...]


def _outside(lines: list[str], first: int, last: int) -> tuple[int, int]:
    """Count tokens in the edge sections outside the function's body."""
    width = passages.SECTION_LINES
    before = lines[(first - 1) // width * width : first - 1]
    after = lines[last : ((last + width - 1) // width) * width]
    return (
        sum(1 for line in before for _ in terms._tokens(line, {})),
        sum(1 for line in after for _ in terms._tokens(line, {})),
    )


def body(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str], digest: _Digest, setters: set[str]
) -> Body | None:
    """Keep call, condition and write positions within a single routine."""
    # Ignore very short wrappers and unbounded bodies.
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
    calls: list[tuple[frozenset[bytes], _Site]] = []
    guards: list[tuple[frozenset[bytes], int, int]] = []
    adjustments = []
    writes: list[_Write] = []
    controls = set()
    checked_scope = False
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return None
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                return None
            if isinstance(
                node,
                (
                    ast.If,
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.Return,
                    ast.Yield,
                    ast.YieldFrom,
                    ast.Try,
                    ast.Assert,
                    ast.Raise,
                    ast.Await,
                    ast.ExceptHandler,
                ),
            ):
                controls.add(node.lineno)
            if isinstance(node, ast.If) and isinstance(node.test, (ast.Name, ast.Attribute)):
                if change := _adjustment(node, digest):
                    adjustments.append(change)
                condition = node.test.id if isinstance(node.test, ast.Name) else node.test.attr
                if last := node.body[-1].end_lineno:
                    guards.append((frozenset(terms.terms(condition, digest)), node.lineno, last))
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                if not checked_scope and name in setters:
                    # The walk also visits calls inside comprehensions, whose
                    # loop targets can shadow a setter without binding it here.
                    setters = setters.difference(_bindings(fn))
                    checked_scope = True
                words = terms.terms(name, digest)
                if len(words) >= 2:
                    calls.append((frozenset(words), _site(node)))
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Call)):
                if target := _write(node, digest, setters):
                    writes.append(target)
            if len(calls) + len(guards) + len(writes) > 128:
                return None
    # The preview contains at most three numbered lines. Store no source text.
    opening = tuple(digest(f"{n}\t{lines[n - 1]}") for n in range(fn.lineno, fn.lineno + 3))
    first = stmts[0].lineno
    prefix, suffix = _outside(lines, first, fn.end_lineno)
    return Body(
        first,
        fn.end_lineno,
        prefix,
        suffix,
        frozenset(controls),
        tuple(calls),
        tuple(guards),
        tuple(adjustments),
        tuple(writes),
        opening,
    )


class _Window(NamedTuple):
    evidence: set[bytes]
    code: set[bytes]
    lines: range


def _in_window(
    doc: terms.Document, start: int, end: int, words: set[bytes], facts: Body
) -> _Window:
    ends = doc.layout.ends
    lo = ends[start - 1] if start else 0
    hi = ends[end]
    width = passages.SECTION_LINES
    if start == (facts.first - 1) // width:
        lo += facts.prefix
    if end == (facts.last - 1) // width:
        hi -= facts.suffix
    lines = range(max(facts.first, start * width + 1), min(facts.last, (end + 1) * width) + 1)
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
    return _Window(evidence, code, lines)


_CAUSE = re.compile(r"(.+?)\s+(?:trigger|cause|prompt|require)s?\s+(?:another\s+)?(.+)", re.I)
_WRITE = re.compile(r"\b(?:set|write|update|change|modify|replace|assign)\b", re.I)


def _written(
    target: str, observation: str, window: _Window, facts: Body, digest: _Digest
) -> set[_Site]:
    # A report can name the property in the symptom and refer to the
    # receiver's metadata in the question. Both must identify the write.
    generic = re.search(r"\s+(?:metadata|attributes?|properties)$", target, re.I)
    requested = _name_words(target, digest)
    observed = _name_words(observation, digest) if generic else ()
    sites: set[_Site] = set()
    for write in facts.writes:
        if write.site[0] not in window.lines:
            continue
        pair = write.owner + write.attribute
        if requested[-len(pair) :] == pair:
            sites.add(write.site)
        if generic and requested[:-1][-len(write.owner) :] == write.owner:
            if any(observed[i : i + len(pair)] == pair for i in range(len(observed))):
                sites.add(write.site)
    return sites


def _operations(
    part: str, words: set[bytes], window: _Window, facts: Body, digest: _Digest, observation: str
) -> set[_Site]:
    code = words & window.code
    if effect := _CAUSE.fullmatch(part):
        condition = terms.terms(effect[1], digest) & words
        action = terms.terms(effect[2], digest) & words
        if not condition or not action:
            return set()
        return {
            site
            for guard, start, end in facts.guards
            if start in window.lines and condition <= guard
            for call, site in facts.calls
            if start < site[0] <= end and site[0] in window.lines and action <= call
        }
    actor = passages.actor_prefix(part)
    if write := _WRITE.search(part):
        if actor and not terms.terms(actor, digest) <= window.code:
            return set()
        return _written(part[write.end() :], observation, window, facts, digest)
    if actor:
        verb, _, obj = part.partition(actor)[2].strip().partition(" ")
        operation = terms.terms(verb, digest) & code
        target = (
            terms.terms(re.sub(r"\b(?:own|another|same)\b", "", obj, flags=re.I), digest) & words
        )
        # A second call or local binding can mention the requested object.
        # Require the distinctive object words on the operation itself.
        if not terms.terms(actor, digest) <= window.evidence or not target <= code:
            return set()
        return {
            site
            for call, site in facts.calls
            if operation & call and target <= call and site[0] in window.lines
        }
    if change := re.search(r"\s(?:adjusted|corrected|recalculated)$", part, re.I):
        fields = terms.terms(part[: change.start()], digest)
        if not words <= window.evidence or len(fields) < 2:
            return set()
        return {
            entry.site
            for entry in facts.adjustments
            if fields == entry.fields
            and entry.start in window.lines
            and entry.site[0] in window.lines
        }
    # Noun reads and a comment alone cannot establish an operation.
    if not words <= window.code:
        return set()
    return {site for call, site in facts.calls if words <= call and site[0] in window.lines}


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
    stop = min((facts.last + width - 1) // width, len(doc.layout.ends))
    for i in range((facts.first - 1) // width, stop):
        j = min(i + 1, stop - 1)
        if not any(doc.active[i : j + 1]):
            continue
        window = _in_window(doc, i, j, p | q | name, facts)
        if not name <= window.code or facts.controls.isdisjoint(window.lines):
            continue
        if not all(
            len(words & window.evidence) >= 2 and (words & window.evidence) - observed
            for _, words in groups
        ):
            continue
        first, second = (
            _operations(part, words, window, facts, digest, observation) for part, words in groups
        )
        if first and second and len(first | second) > 1:
            return True
    return False
