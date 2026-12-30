"""Display indexed declaration associations without choosing files for an answer."""

from __future__ import annotations

import ast
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Literal, NamedTuple

from loom import file_claims, file_passage_terms, file_passages, file_report_lead
from loom.file_intent import IDENTIFIER_PART, class_subject
from loom.file_links import _DIRECTION
from loom.file_local_calls import source_tree
from loom.file_passage_links import Links
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, source_command
from loom.file_sources import _digest, _limit_request, _terms
from loom.file_validators import _bindings

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_sources import SourceCatalog


class EvidenceSpan(NamedTuple):
    """One inclusive range of indexed lines."""

    path: str
    start_line: int
    end_line: int


class DeclarationEvidence(NamedTuple):
    """Caller and target declarations, or a named declaration and a matching key section."""

    kind: Literal["indexed_class_call", "indexed_member_call", "matching_key_spelling"]
    origin: EvidenceSpan
    related: EvidenceSpan


def _span(row: _Declaration) -> EvidenceSpan:
    return EvidenceSpan(row.path, row.start, row.end)


class Site(NamedTuple):
    declaration: _Declaration
    loads: tuple[tuple[bytes, int], ...]
    calls: frozenset[bytes] = frozenset()
    sole_calls: frozenset[bytes] = frozenset()
    body: file_report_lead.Body | None = None


def _member_words(name: str) -> str:
    parts = IDENTIFIER_PART.findall(name)
    return " ".join(parts) if len(parts) >= 2 and "".join(parts) == name.replace("_", "") else ""


def _spellings(text: str, keys: set[bytes]) -> set[tuple[bytes, int, int]]:
    # The parser normalizes identifiers. Compare the original spelling
    # at the byte offset used by the syntax tree.
    if not keys:
        return set()
    found = set()
    for number, content in enumerate(text.encode().split(b"\n"), 1):
        for word in re.finditer(rb"\b[A-Z_]\w*\b", content):
            if word[0].isupper() and (name := _digest(word[0].decode("ascii"))) in keys:
                found.add((name, number, word.start()))
    return found


def _body_site(
    row: _Declaration,
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    spellings: set[tuple[bytes, int, int]],
    targets: set[str],
) -> Site:
    if not spellings and not targets:
        return Site(row, ())
    loads = []
    calls = set()
    pending: list[ast.AST] = list(fn.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id.isupper():
            symbol = _digest(node.id)
            if (
                symbol,
                node.lineno,
                node.col_offset,
            ) in spellings and node.end_col_offset == node.col_offset + len(node.id):
                loads.append((symbol, node.lineno))
        if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            if name in targets:
                calls.add(_digest(name))
        pending.extend(ast.iter_child_nodes(node))
    return Site(row, tuple(loads), frozenset(calls))


def _definitions(
    path: str,
    tree: ast.Module | ast.ClassDef,
    lines: list[str],
    scope: str,
    rows: Mapping[str, _Declaration],
    spellings: set[tuple[bytes, int, int]],
    targets: Mapping[str, set[str]],
    setters: set[str],
) -> Iterator[tuple[str, Site]]:
    bindings = _bindings(tree, namespace_only=True)
    for node in tree.body:
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = scope + "::" + node.name
        row = rows.get(name)
        if (
            not row
            or row.path != path
            or row.name != node.name
            or bindings[node.name] != 1
            or (row.start, row.end) != (node.lineno, node.end_lineno)
        ):
            continue
        if isinstance(node, ast.ClassDef):
            if isinstance(tree, ast.Module) and row.kind == "class":
                yield name, Site(row, ())
                yield from _definitions(path, node, lines, name, rows, spellings, targets, setters)
        elif row.kind == "function" or (isinstance(tree, ast.ClassDef) and row.kind == "method"):
            site = _body_site(row, node, spellings, targets.get(name, set()))
            if isinstance(tree, ast.Module):
                site = site._replace(body=file_report_lead.body(node, lines, _digest, setters))
            yield name, site


def _section_start(row: _Declaration, first: int) -> int:
    return max(row.start, min(first, row.end - file_passages.SECTION_LINES + 1))


def _check_reads(
    spellings: set[tuple[bytes, int, int]], keys: set[bytes], sites: dict[str, Site]
) -> None:
    # A link records a section, not the token that made it. Require the
    # checked name to be the only spelling there, including dotted names,
    # imports and unindexed scopes. Count the displayed lines too.
    if not keys:
        return
    counts = Counter((name, line) for name, line, _ in spellings)
    size = file_passages.SECTION_LINES
    ambiguous: set[bytes] = set()
    for site in sites.values():
        for name, line in site.loads:
            if name not in keys:
                continue
            first = (line - 1) // size * size + 1
            start = _section_start(site.declaration, first)
            span = range(min(first, start), max(first, start) + size)
            if sum(counts[name, i] for i in span) != 1:
                ambiguous.add(name)
    # Discard the entire association. Removing just one conflicting
    # load could make a second site appear unique.
    if ambiguous:
        for key, site in sites.items():
            sites[key] = site._replace(loads=tuple(x for x in site.loads if x[0] not in ambiguous))


def _mark_sole_calls(
    catalog: FileCatalog, sources: Mapping[str, str], sites: dict[str, Site]
) -> None:
    # The lexical index masks interpolations and clips long lines. Before a
    # caller claims a helper, exclude its spelling anywhere in a third file.
    names = {
        (edge.target.name, edge.caller.path, edge.target.path)
        for edge in catalog._links
        if edge.kind == "calls"
        and edge.caller.path != edge.target.path
        and (caller := sites.get(edge.caller.qualified))
        and _digest(edge.target.name) in caller.calls
        and _member_words(edge.target.name)
    }
    if not names or len(names) > 64:
        return
    # Python normalizes identifiers before binding them. Bound normalization
    # work on long combining sequences and leave the caller open if uncertain.
    normalized = {}
    for path, text in sources.items():
        if text.isascii():
            continue
        if re.search(r"[^\x00-\x7f]{512}", text):
            return
        normalized[path] = unicodedata.normalize("NFKC", text)
    unique = {
        _digest(name)
        for name, origin, destination in names
        if not any(
            name in text or name in normalized.get(file, "")
            for file, text in sources.items()
            if file not in (origin, destination)
        )
    }
    for qualified, site in sites.items():
        if site.calls & unique:
            sites[qualified] = site._replace(sole_calls=site.calls & unique)


def can_verify(catalog: FileCatalog) -> bool:
    """Check the declaration budget before a deferred reader opens the checkout."""
    modules = catalog._modules
    return (
        not catalog.path_prefix
        and catalog.extension in ("", ".py")
        and 2 <= len(modules) <= 64
        and all(m.path.endswith(".py") and m.size_bytes is not None for m in modules)
        and sum(m.size_bytes or 0 for m in modules) <= 1024 * 1024
        and sum(map(len, catalog._owners.values())) <= 4096
    )


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module], links: Links
) -> dict[str, Site]:
    """Verify only linked endpoints and discard the syntax trees after setup."""
    if not links or not sources or not can_verify(catalog):
        return {}
    declarations = [row for group in catalog._owners.values() for row in group]
    counts = Counter(row.qualified for row in declarations)
    rows = {
        r.qualified: r for r in declarations if counts[r.qualified] == 1 and r.tier == "treesitter"
    }
    names = {
        (r.path, _digest(r.name.upper()))
        for r in rows.values()
        if r.kind == "function" and r.qualified.count("::") == 1
    }
    calls = {
        (e.caller.path, e.target.path, _digest(e.target.name))
        for e in catalog._links
        if e.kind == "calls"
        and (
            e.target.kind == "class"
            or (e.caller.qualified.count("::") == 2 and _member_words(e.caller.name))
        )
    }
    paths: set[str] = set()
    keys: dict[str, set[bytes]] = defaultdict(set)
    reads: dict[str, set[bytes]] = defaultdict(set)
    for group in links.values():
        for link in group:
            a, b = (link.a, link.b) if link.from_left else (link.b, link.a)
            if link.kind == "state" and (a, link.symbol) in names:
                keys[a].add(link.symbol)
                keys[b].add(link.symbol)
                reads[b].add(link.symbol)
            elif link.kind in ("typed", "construct") and (a, b, link.symbol) in calls:
                paths.update((a, b))
    paths.update(keys)
    if (
        sum(m.size_bytes or 0 for m in catalog._modules if m.path in paths and m.path not in trees)
        > file_passage_terms.EXTRA_PARSE_BYTES
    ):
        return {}
    targets: dict[str, set[str]] = defaultdict(set)
    for edge in catalog._links:
        if edge.kind == "calls" and edge.caller.path in paths and edge.target.path in paths:
            targets[edge.caller.qualified].add(edge.target.name)
    verified: dict[str, Site] = {}
    try:
        modules = {path: source_tree(path, sources, trees) for path in sorted(paths)}
        setters = file_report_lead.setter_names(modules, sources)
        for path, tree in modules.items():
            module = path[:-3].replace("/", ".") if "/" in path else "/" + path
            spellings = _spellings(sources[path], keys[path])
            sites_by_name = dict(
                _definitions(
                    path,
                    tree,
                    sources[path].split("\n"),
                    module,
                    rows,
                    spellings,
                    targets,
                    setters[path],
                )
            )
            _check_reads(spellings, reads[path], sites_by_name)
            verified.update(sites_by_name)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}
    _mark_sole_calls(catalog, sources, verified)
    return verified


def _supported(sources: SourceCatalog, row: _Declaration) -> bool:
    site = sources._declaration_sites.get(row.qualified)
    return site is not None and site.declaration is row


def _subject(sources: SourceCatalog, report: str) -> _Declaration | None:
    marks = [m[2] for m in file_claims._MARK.finditer(report)]
    if len(marks) > 1 or report.count("@") != len(marks):
        return None
    names = set(marks)
    for word in file_claims._WORD.finditer(report):
        name = word[0]
        if name.islower() and "_" not in name.strip("_"):
            continue
        # A sentence can open with one of two competing owners. Ignore
        # only ordinary openers that do not themselves name declarations.
        if (
            word.start() == 0
            and name in {"A", "An", "The", "I", "My", "We", "Our", "This", "In", "When"}
            and name not in sources.catalog._owners
        ):
            continue
        names.add(name)
    if len(names) != 1:
        return None
    name = names.pop()
    rows = sources.catalog._owners.get(name, ())
    if len(rows) != 1 or not re.search(r"(?<![\w.:-])" + re.escape(name) + r"(?![\w.:-])", report):
        return None
    row = rows[0]
    if row.kind == ("function" if marks else "class") and row.qualified.count("::") == 1:
        return row
    return None


def _separate_actions(
    sources: SourceCatalog,
    owner: _Declaration,
    caller: _Declaration,
    target: _Declaration,
    actions: tuple[str, str],
) -> bool:
    """One question identifies the call, the other names operations on the same class."""

    def terms(name: str) -> set[bytes]:
        return file_passage_terms.terms(name, _digest)

    anchor = terms(owner.name) if target is owner else terms(caller.name) & terms(target.name)
    left, right = map(terms, actions)
    for focus, other in ((left - right, right - left), (right - left, left - right)):
        if not anchor & focus:
            continue
        evidence: set[bytes] = set()
        for site in sources._declaration_sites.values():
            row = site.declaration
            if (
                row is caller
                or row.path != owner.path
                or row.kind not in ("function", "method")
                or row.qualified.rpartition("::")[0] != owner.qualified
                or not owner.start < row.start <= row.end <= owner.end
            ):
                continue
            words = terms(row.name)
            if words <= other:
                evidence.update(words)
        if len(evidence) >= 2:
            return True
    return False


def _calls(
    sources: SourceCatalog,
    owner: _Declaration,
    question: str,
    actions: tuple[str, str],
    *,
    preview: bool,
) -> tuple[DeclarationEvidence, ...]:
    catalog = sources.catalog
    requests = " ".join(actions)
    if _DIRECTION.search(requests):
        return ()
    members = []
    for group in catalog._owners.values():
        for row in group:
            if row.path != owner.path or row.qualified.rpartition("::")[0] != owner.qualified:
                continue
            words = _member_words(row.name)
            if words and re.search(r"\b" + words + r"\b", question, re.I):
                members.append(row)
    if len(members) > 1:
        return ()
    if members:
        member = members[0]
        if not owner.start < member.start <= member.end <= owner.end:
            return ()
    elif owner.name.lower() not in file_claims._WORD.findall(requests.lower()):
        return ()
    calls = [
        edge
        for edge in catalog._links
        if edge.kind == "calls" and (edge.caller is members[0] if members else edge.target is owner)
    ]
    if len(calls) != 1:
        return ()
    a, b = calls[0].caller, calls[0].target
    if not _supported(sources, a) or not _supported(sources, b):
        return ()
    if _digest(b.name) not in sources._declaration_sites[a.qualified].calls:
        return ()
    if preview and not _separate_actions(sources, owner, a, b, actions):
        return ()
    # A passage link records a pair of paths and a target spelling, not a caller id.
    if any(
        other is not calls[0]
        and other.kind == "calls"
        and other.caller.path == a.path
        and other.target.path == b.path
        and other.target.name == b.name
        for other in catalog._links
    ):
        return ()
    pair = (a.path, b.path) if a.path < b.path else (b.path, a.path)
    for link in sources._passage_links.get(pair, ()):
        if (
            link.kind == ("typed" if members else "construct")
            and link.from_left == (a.path < b.path)
            and link.symbol == _digest(b.name)
        ):
            return (
                DeclarationEvidence(
                    "indexed_member_call" if members else "indexed_class_call", _span(a), _span(b)
                ),
            )
    return ()


def _keys(sources: SourceCatalog, owner: _Declaration) -> tuple[DeclarationEvidence, ...]:
    key = owner.name.upper()
    key_digest = _digest(key)
    matches = [
        edge
        for group in sources._passage_links.values()
        for edge in group
        if edge.kind == "state" and edge.symbol == key_digest
    ]
    if len(matches) != 1:
        return ()
    edge = matches[0]
    origin, related = (edge.a, edge.b) if edge.from_left else (edge.b, edge.a)
    writes, reads = (edge.left, edge.right) if edge.from_left else (edge.right, edge.left)
    if origin != owner.path or len(writes) != 1 or not 1 <= len(reads) <= 2:
        return ()
    spelling = _digest("@" + key)
    if {doc.path for doc in sources._documents if spelling in doc.positions} != {origin, related}:
        return ()
    size = file_passages.SECTION_LINES
    loads = sources._declaration_sites[owner.qualified].loads
    if sum(symbol == edge.symbol for symbol, _ in loads) != 1:
        return ()
    result: list[DeclarationEvidence] = []
    # A one-line site's exclusive upper window bound identifies its section.
    for _, end in reads:
        first, last = (end - 1) * size + 1, end * size
        # Anchor on the checked load. The section can start in the
        # previous method or extend beyond the end of the file.
        readers = [
            site.declaration
            for site in sources._declaration_sites.values()
            if site.declaration.path == related
            for symbol, line in site.loads
            if symbol == edge.symbol and first <= line <= last
        ]
        if len(readers) != 1:
            return ()
        row = readers[0]
        # Keep a full section of context, even at a method boundary.
        first = _section_start(row, first)
        last = first + size - 1
        if last > row.end or (result and result[-1].related.end_line >= first):
            return ()
        result.append(
            DeclarationEvidence(
                "matching_key_spelling", _span(owner), EvidenceSpan(related, first, last)
            )
        )
    return tuple(result)


def named_question(
    sources: SourceCatalog,
    question: str,
) -> tuple[_Declaration, tuple[str, str, str]] | None:
    """Find the named subject. Callers must still verify it in source."""
    catalog = sources.catalog
    paths = catalog.source_paths
    if (
        type(question) is not str
        or not question.isascii()
        or catalog.path_prefix
        or catalog.extension not in ("", ".py")
        or not paths
        or not all(p.endswith(".py") for p in paths)
        or {doc.path for doc in sources._documents} != set(paths)
        or {doc.path for doc in sources._passage_docs}
        != {p for p in paths if file_passages._eligible(p)}
        or not (parts := file_passages.actions(question))
        or _EXCLUSION.search(question)
        or _OTHER_INTENT.search(question)
        or file_passages._SEARCH_SCOPE.search(question)
        or source_command(question, catalog._owners) != question
        or not (owner := _subject(sources, parts[0]))
        or any(
            class_subject(part)
            or any(m.start() and not m[0].islower() for m in file_claims._WORD.finditer(part))
            for part in parts[1:]
        )
        or _limit_request(catalog, question) is not None
        or file_claims.recognized(catalog, question, _terms)
    ):
        return None
    return owner, parts


def associations(
    sources: SourceCatalog, question: str, *, preview: bool = False
) -> tuple[DeclarationEvidence, ...]:
    if not sources._passage_links or not (request := named_question(sources, question)):
        return ()
    owner, parts = request
    if not _supported(sources, owner):
        return ()
    if owner.kind == "function":
        # A shared key spelling can guide inspection but does not identify a call.
        facts = () if preview else _keys(sources, owner)
    else:
        facts = _calls(sources, owner, question, (parts[1], parts[2]), preview=preview)
    if facts and _locations(question, (facts[0].origin.path, facts[0].related.path)):
        return facts
    return ()
