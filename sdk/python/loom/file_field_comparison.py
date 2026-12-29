"""Compare a field set before an indexed call with a check in its target."""

from __future__ import annotations

import re
from collections.abc import Mapping
from math import isclose
from typing import NamedTuple

from loom import file_linked_preview as preview
from loom import file_passage_links as links
from loom import file_passage_terms as terms
from loom.file_catalog import FileCatalog, _Declaration
from loom.file_links import Link
from loom.file_passage_pairs import competing_caller
from loom.file_passages import SECTION_LINES, Match
from loom.file_selection import _locations
from loom.file_sources import _FILE_BYTES, SourceCatalog, _digest

_HEADER = re.compile(r"(?:(?:export )?function |func (?:\((\w+) \*?(\w+)\) )?)(\w+)\s*\(\s*(\w*)")
_EXIT = re.compile(r"\b(?:return|break|continue|goto|throw|panic)\b")
_BIND = r"(?:(?:const|let|var) )?"
_Lines = tuple[int, int, int]


class _Peak(NamedTuple):
    lines: range
    words: set[str]


def _peak(match: Match, doc: terms.Document, words: set[str]) -> _Peak | None:
    scores = match.windows
    if not scores:
        return None
    n = max(scores, key=scores.__getitem__)
    if sum(isclose(v, scores[n], rel_tol=1e-12) for v in scores.values()) != 1:
        return None
    hits = {w for w in words if preview._in_code(doc, ((n, n + 1),), {_digest(w)})}
    if len(hits) < 2:
        return None
    return _Peak(range(n * SECTION_LINES + 1, (n + 2) * SECTION_LINES + 1), hits)


def _incoming(request: preview.Assessment, lead: _Peak) -> Link | None:
    catalog = request.sources.catalog
    path, symbol = next(iter(request.preview.items()))
    # Short declarations can share a passage. Keep the actual lines inside
    # the declaration and never choose between two incoming calls.
    edges = [
        e
        for e in catalog._links
        if e.kind == "calls"
        and e.target.path == path
        and e.target.start < lead.lines.stop
        and e.target.end >= lead.lines.start
    ]
    if len(edges) != 1 or catalog._links_omitted:
        return None
    edge = edges[0]
    source, target = edge.caller.path, edge.target
    if (
        not path.endswith((".go", ".js"))
        or source.rpartition(".")[2] != path.rpartition(".")[2]
        or len(catalog._owners[target.name]) != 1
    ):
        return None
    if symbol and symbol not in (target.name, target.qualified.replace("::", ".")):
        return None
    groups = request.sources._passage_links
    name = _digest(target.name)
    sites = [
        site
        for site in groups.get((min(source, path), max(source, path)), ())
        if site.from_left == (source < path) and site.symbol == name
    ]
    if (
        len(sites) != 1
        or sites[0].kind != "typed"
        or competing_caller(sites[0], (d.path for d in request.sources._passage_docs), groups)
    ):
        return None
    return edge


class Comparison(NamedTuple):
    edge: Link
    writer: range
    reader: range
    prefixes: tuple[str, ...]
    actions: set[str]
    report: set[str]

    @property
    def paths(self) -> tuple[str, str]:
        return self.edge.caller.path, self.edge.target.path


def plan(request: preview.Assessment, questions: tuple[str, str]) -> Comparison | None:
    """Check both questions before requesting either source text."""
    matches = request.matches
    if (
        len(request.preview) != 1
        or len(matches) < 2
        or matches[0].path not in request.preview
        or isclose(matches[0].score, matches[1].score, rel_tol=1e-12)
        or request.pair
    ):
        return None
    docs = {d.path: d for d in request.sources._passage_docs}
    whole = set(terms._parts(request.query))
    lead = _peak(matches[0], docs[matches[0].path], whole)
    if not lead or not (edge := _incoming(request, lead)):
        return None
    caller = edge.caller.path
    report = set(terms._parts(request.query.partition(questions[0])[0]))
    match = next((m for m in matches if m.path == caller), None)
    other = _peak(match, docs[caller], whole) if match else None
    if not other or not (other.words - lead.words) & report:
        return None
    first, second = (set(terms._parts(part)) for part in questions)
    # Only complete a whole word that neither passage already explains.
    missing = first - second - lead.words - other.words
    prefixes = tuple(
        w.lower()
        for w in re.findall(r"\b[a-zA-Z]+\b", questions[0])
        if links._WORD.fullmatch(w) and terms._base(w.lower()) in missing
    )
    actions = (second - first) & lead.words
    if not prefixes or not actions:
        return None
    result = Comparison(edge, other.lines, lead.lines, prefixes, actions, report)
    return result if _locations(request.query, result.paths) else None


class _Body(NamedTuple):
    code: dict[int, str]
    receiver: str
    owner: str
    argument: str


class _Page:
    """Mask literals and comments once per verified file, including multiline regions."""

    def __init__(self, path: str, text: str) -> None:
        self.lines = text.split("\n")
        self.regions = links._Regions(text)
        for _ in links._words(path, text, self.regions):
            pass

    def body(self, d: _Declaration) -> _Body | None:
        # A typed link covers at most the first 64 lines of its target.
        if d.end - d.start >= 64 or not 1 <= d.start <= d.end <= len(self.lines):
            return None
        code = {}
        depth = 0
        for n in range(d.start, d.end + 1):
            line = self.lines[n - 1]
            if len(line) > terms._MAX_LINE:
                return None
            off = self.regions.starts[n - 1]
            masked = "".join(
                c if self.regions.mask[off + k] == 1 else " " for k, c in enumerate(line)
            )
            code[n] = masked.strip().removesuffix(";")
            if (
                ";" in code[n]
                or n > d.start
                and (depth <= 0 or re.search(r"\b(?:func|function)\b|=>", code[n]))
            ):
                return None
            depth += code[n].count("{") - code[n].count("}")
        header = _HEADER.match(code[d.start])
        if not header or header[3] != d.name:
            return None
        if depth or not code[d.start].endswith("{") or code[d.end] != "}":
            return None
        return _Body(code, header[1] or "", header[2] or "", header[4])

    def fits(self, numbers: _Lines) -> bool:
        rows = [self.lines[n - 1].strip() for n in numbers]
        return sum(len(r.encode()) for r in rows) <= 124 and all(
            len(r) >= 3 and r.replace("\t", "").isprintable() for r in rows
        )


def _rebound(code: dict[int, str], name: str, after: int, before: int) -> bool:
    return any(
        re.search(rf"\b{name}(?:\s*,\s*\w+)*\s*[:+*/&|?-]{{0,2}}=(?![=>])", line)
        for n, line in code.items()
        if after < n < before
    )


def _consumer(body: _Body, case: Comparison) -> tuple[str, _Lines] | None:
    target = case.edge.target
    code, receiver = body.code, body.argument
    if not receiver:
        return None
    # A field of the same name on a different object is not a use of the argument.
    read = re.compile(rf"{_BIND}(\w+)\s*:?=\s*{receiver}\.(\w+)(?:\[\d+\])?")
    reads = [
        (n, m[1], m[2])
        for n, line in code.items()
        if n in case.reader
        and (m := read.fullmatch(line))
        and m[2].lower().startswith(case.prefixes)
        and m[2].lower() not in case.prefixes
    ]
    if len(reads) != 1:
        return None
    n, local, field = reads[0]
    if _rebound(code, rf"{receiver}(?:\.{field})?", target.start, n):
        return None
    # The local must feed a lookup whose result guards the requested call.
    lookup = code.get(n + 1, "")
    binding = re.fullmatch(
        rf"{_BIND}(?:\w+,\s*)?(\w+)\s*:?=\s*[\w.]+(?:\[{local}\]|\({local}\))", lookup
    )
    if (
        not binding
        or not case.report.intersection(terms._parts(lookup))
        or not re.fullmatch(rf"if\s*(?:{binding[1]}|\({binding[1]}\))\s*\{{", code.get(n + 2, ""))
    ):
        return None
    for i in range(n + 3, min(target.end, case.reader.stop)):
        line = code[i]
        if (op := re.fullmatch(r"(\w+)\([^()]*\)", line)) and terms._base(
            op[1].lower()
        ) in case.actions:
            return (field, (n, n + 1, i)) if code[i + 1] == "}" else None
        if "{" in line or "}" in line or _EXIT.search(line):
            break
    return None


def _producer(
    catalog: FileCatalog, page: _Page, case: Comparison, owner: str, field: str
) -> _Lines | None:
    edge = case.edge
    body = page.body(edge.caller)
    if not body or owner and body.owner != owner:
        return None
    code = body.code
    name = re.escape(edge.target.name)
    calls = [n for n, s in code.items() if re.search(rf"\b{name}\s*\(", s)]
    if len(calls) != 1 or calls[0] >= case.writer.stop + SECTION_LINES:
        return None
    call = calls[0]
    callee = rf"{body.receiver}\.{name}" if owner else name
    argument = re.fullmatch(rf"{callee}\((\w+)\)", code[call])
    if not argument or _rebound(code, callee, edge.caller.start, call):
        return None
    receiver, stop = argument[1], call
    # Also accept a single local factory immediately supplying the argument.
    factory = re.fullmatch(rf"{_BIND}{receiver}\s*:?=\s*(\w+)\(\w*\)", code.get(call - 1, ""))
    if factory:
        owners = catalog._owners.get(factory[1], ())
        if (
            len(owners) != 1
            or owners[0].path != edge.caller.path
            or _rebound(code, factory[1], edge.caller.start, call)
        ):
            return None
        made = page.body(owners[0])
        if not made or made.owner:
            return None
        code = made.code
        returns = [(n, s) for n, s in code.items() if re.search(r"\breturn\b", s)]
        if len(returns) != 1 or not (obj := re.fullmatch(r"return (\w+)", returns[0][1])):
            return None
        stop, receiver = returns[0][0], obj[1]
    writes = [n for n, s in code.items() if re.match(rf"{receiver}\.{field}\s*=(?![=>])", s)]
    if len(writes) != 1:
        return None
    n = writes[0]
    # An intervening exit, use of the object itself or another access to the
    # chosen field makes the handoff uncertain. Other fields may be initialized.
    touched = re.compile(rf"\b{receiver}\b(?!\.(?!{field}\b)\w+)")
    if (
        n not in case.writer
        or n >= min(stop, call)
        or any(_EXIT.search(code[i]) or touched.search(code[i]) for i in range(n + 1, stop))
        or not case.report.intersection(terms._parts(code.get(n - 1, "")), terms._parts(code[n]))
    ):
        return None
    return n - 1, n, call


def suggest(
    sources: SourceCatalog, comparison: Comparison, checked: Mapping[str, str]
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Inspect the supplier before the consumer, using the already verified text."""
    if (
        checked.keys() != set(comparison.paths)
        or sum(len(s.encode()) for s in checked.values()) > _FILE_BYTES
        or any("\r" in s.replace("\r\n", "") for s in checked.values())
    ):
        return ()
    caller, path = comparison.paths
    target = _Page(path, checked[path])
    body = target.body(comparison.edge.target)
    if not body:
        return ()
    found = _consumer(body, comparison)
    if not found or not target.fits(found[1]):
        return ()
    source = _Page(caller, checked[caller])
    setup = _producer(sources.catalog, source, comparison, body.owner, found[0])
    return ((caller, setup), (path, found[1])) if setup and source.fits(setup) else ()
