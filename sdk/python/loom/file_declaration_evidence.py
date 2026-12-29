"""Display indexed declaration associations without choosing files for an answer."""

from __future__ import annotations

import re
from bisect import bisect_right
from typing import TYPE_CHECKING, Literal, NamedTuple

from loom import file_claims, file_passages
from loom.file_intent import IDENTIFIER_PART, class_subject
from loom.file_links import _DIRECTION
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, source_command
from loom.file_sources import _digest, _limit_request, _literal, _terms

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration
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


def _supported(sources: SourceCatalog, row: _Declaration) -> bool:
    # Declaration equality ignores tier and extent. Two overloads can compare equal.
    peers = [
        other
        for other in sources.catalog._owners.get(row.name, ())
        if other.qualified == row.qualified
    ]
    module = row.path[:-3].replace("/", ".") if "/" in row.path else "/" + row.path
    scope, *names = row.qualified.split("::")
    # A missing name at the declaration can expose a same-size source mismatch.
    doc = next((d for d in sources._documents if d.path == row.path), None)
    word = _literal(row.name) or next(_terms(row.name), None)
    if doc is None or word is None:
        return False
    section = (row.start - 1) // file_passages.SECTION_LINES
    return (
        row.tier == "treesitter"
        and len(peers) == 1
        and peers[0] is row
        and scope == module
        and 1 <= len(names) <= 2
        and names[-1] == row.name
        and all(part.isidentifier() for part in names)
        and any(
            doc.layout.code[i] and bisect_right(doc.layout.ends, i) == section
            for i in doc.positions.get(word, ())
        )
    )


def _subject(sources: SourceCatalog, report: str) -> _Declaration | None:
    marks = [m[2] for m in file_claims._MARK.finditer(report)]
    if len(marks) > 1 or report.count("@") != len(marks):
        return None
    names = set(marks)
    for word in file_claims._WORD.finditer(report):
        name = word[0]
        if name.islower() and "_" not in name.strip("_"):
            continue
        if not file_claims._is_prose(name, opening=word.start() == 0):
            names.add(name)
    if len(names) != 1:
        return None
    name = names.pop()
    rows = sources.catalog._owners.get(name, ())
    if len(rows) != 1 or not re.search(r"(?<![\w.:-])" + re.escape(name) + r"(?![\w.:-])", report):
        return None
    row = rows[0]
    if (
        _supported(sources, row)
        and row.kind == ("function" if marks else "class")
        and row.qualified.count("::") == 1
    ):
        return row
    return None


def _calls(
    sources: SourceCatalog, owner: _Declaration, question: str, requests: str
) -> tuple[DeclarationEvidence, ...]:
    catalog = sources.catalog
    if _DIRECTION.search(requests):
        return ()
    members = []
    for group in catalog._owners.values():
        for row in group:
            if row.path != owner.path or row.qualified.rpartition("::")[0] != owner.qualified:
                continue
            parts = IDENTIFIER_PART.findall(row.name)
            if (
                len(parts) >= 2
                and "".join(parts) == row.name.replace("_", "")
                and re.search(r"\b" + " ".join(parts) + r"\b", question, re.I)
            ):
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


def _sections(sources: SourceCatalog, path: str, key: str) -> set[int]:
    # The case-sensitive index scans full lines. A second spelling at the end
    # of a long line can escape the folded index's comment and literal masks.
    # Require the leading term to be unique in the full section as well.
    sections = []
    for docs, word in (
        (sources._documents, _digest("@" + key)),
        (sources._documents, next(_terms(key), None)),
        (sources._passage_docs, _digest("@" + key.lower())),
    ):
        doc = next((d for d in docs if d.path == path), None)
        if doc is None or word is None:
            return set()
        hits: dict[int, bool] = {}
        for offset in doc.positions.get(word, ()):
            index = bisect_right(doc.layout.ends, offset)
            hits[index] = index not in hits and doc.layout.code[offset] == 1
        sections.append({index for index, ok in hits.items() if ok})
    return set.intersection(*sections)


def _keys(sources: SourceCatalog, owner: _Declaration) -> tuple[DeclarationEvidence, ...]:
    key = owner.name.upper()
    matches = [
        edge
        for group in sources._passage_links.values()
        for edge in group
        if edge.kind == "state" and edge.symbol == _digest(key)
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
    if (
        sum(
            owner.start < n * size + 1 and (n + 1) * size <= owner.end
            for n in _sections(sources, origin, key)
        )
        != 1
    ):
        return ()
    sections = _sections(sources, related, key)
    result = []
    # A one-line site's exclusive upper window bound identifies its section.
    for _, end in reads:
        first, last = (end - 1) * size + 1, end * size
        readers = [
            row
            for group in sources.catalog._owners.values()
            for row in group
            if row.path == related
            and row.kind in ("function", "method")
            and row.start <= first <= last <= row.end
        ]
        if end - 1 not in sections or len(readers) != 1 or not _supported(sources, readers[0]):
            return ()
        result.append(
            DeclarationEvidence(
                "matching_key_spelling", _span(owner), EvidenceSpan(related, first, last)
            )
        )
    return tuple(result)


def associations(sources: SourceCatalog, question: str) -> tuple[DeclarationEvidence, ...]:
    catalog = sources.catalog
    paths = catalog.source_paths
    if (
        type(question) is not str
        or not question.isascii()
        or catalog.path_prefix
        or catalog.extension not in ("", ".py")
        or not sources._passage_links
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
        or any(class_subject(part) for part in parts[1:])
        or _limit_request(catalog, question) is not None
        or file_claims.recognized(catalog, question, _terms)
    ):
        return ()
    facts = (
        _keys(sources, owner)
        if owner.kind == "function"
        else _calls(sources, owner, question, " ".join(parts[1:]))
    )
    if facts and _locations(question, (facts[0].origin.path, facts[0].related.path)):
        return facts
    return ()
