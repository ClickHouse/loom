"""A document's anchors as a read serves them to its caller.

Everyone is served each anchor's declaration, section, state and whether it tracks code.
Its code details (repository, path, name, lines, commits) go only to a caller who reads
the repository's trunk code namespace; anyone else gets them empty. A warning's detail
that names code state (a commit) is likewise served only to a caller who reads every
repository of the document's scope.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from server.code.app.repo_scope import Repository, repositories_by_id
from server.core.ch import own_write_reads
from server.knowledge.api.models_anchors import AnchorOut, AnchorWarningOut, CoverageOnly
from server.knowledge.api.models_knowledge import KnowledgeOutlineOutput, _OutlineEntry
from server.knowledge.app.anchoring import decode_warnings
from server.knowledge.app.code_readers import CodeReaders
from server.knowledge.domain.anchor_grammar import PARSE_VERSION, AnchorWarning
from server.knowledge.domain.anchor_rows import AnchorRow
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.sections import DocSection, SectionLookup, from_record
from server.knowledge.store import document_anchors, document_parses
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow

# the warnings whose detail is a commit of the scope's repositories
_CODE_STATE_DETAILS = frozenset({"glob_matches_nothing", "symbol_unresolved"})


def _coverage_only(row: AnchorRow) -> CoverageOnly:
    if row["kind"] == "glob":
        return "glob"
    if row["kind"] == "file" and not row["tracks"]:
        return "file_no_names"
    return ""


def _served(row: AnchorRow, where: SectionLookup, reader: bool) -> AnchorOut:
    out = AnchorOut.model_validate(
        {
            "anchor_key": row["anchor_key"],
            "section": where.address(row["section_key"]),
            "section_key": row["section_key"],
            "channel": row["channel"],
            "kind": row["kind"],
            "declared": row["declared"],
            "state": row["state"],
            "reason": row["reason"],
            "tracks": bool(row["tracks"]),
            "coverage_only": _coverage_only(row),
        }
    )
    if not reader:
        return out
    named = row["kind"] == "symbol" and row["qualified_name"] != "*"
    return out.model_copy(
        update={
            "code_details": True,
            "repo_id": row["repo_id"],
            "path": row["path"],
            "name": row["qualified_name"] if named else "",
            "start_line": int(row["start_line"]),
            "end_line": int(row["end_line"]),
            "anchored_commit": row["anchored_commit"],
            "checked_commit": row["checked_commit"],
        }
    )


def served(
    rows: Sequence[AnchorRow], where: SectionLookup, readable: Collection[str]
) -> list[AnchorOut]:
    """The live `rows` as served to a caller who reads the code namespaces `readable`,
    each section named by `where`, in text order of their sections, then by channel and
    declaration. The store's order (code namespace, path, name, a key hashing the
    document's address) would vary from one document to the next and tell a refused
    row's repository."""
    live = sorted(
        (r for r in rows if r["tombstoned_at"] is None),
        key=lambda r: (where.start(r["section_key"]), r["channel"], r["declared"]),
    )
    return [_served(r, where, r["code_namespace"] in readable) for r in live]


def _warning_served(w: AnchorWarning, *, reads_scope: bool) -> AnchorWarningOut:
    out = AnchorWarningOut.model_validate(w.as_json())
    if reads_scope or w.code not in _CODE_STATE_DETAILS:
        return out
    return out.model_copy(update={"detail": ""})


def warnings_served(
    warnings: Sequence[AnchorWarning], *, reads_scope: bool
) -> list[AnchorWarningOut]:
    """`warnings` as served to a caller; `reads_scope`: one who reads every repository of
    the document's scope, who is also served the commits they name."""
    return [_warning_served(w, reads_scope=reads_scope) for w in warnings]


@dataclass(frozen=True)
class DocumentAnchors:
    """A live document's parse record and its live anchor rows; no record when its
    document has none, or only a deleted one's."""

    record: ParseRow | None = None
    rows: list[AnchorRow] = field(default_factory=list)


async def read(doc: DocumentRow) -> DocumentAnchors:
    """The parse record of `doc` and its live anchors, in the repositories the record
    names and in none."""
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    with own_write_reads():  # a document written a call ago
        rec = (await document_parses.records(org, ns, [uri])).get(uri)
        if rec is None or rec["tombstoned_at"] is not None:
            return DocumentAnchors()
        cns = {""} | {r.code_namespace for r in _scope_repositories(org, rec["repo_ids"])}
        found = await document_anchors.for_documents(
            org, ns, [uri], code_namespaces=sorted(cns), with_tombstones=False
        )
    return DocumentAnchors(rec, found.get(uri, []))


def _scope_repositories(org: str, repo_ids: Sequence[str]) -> list[Repository]:
    """The configured repositories among `repo_ids`; the registry is not read for none."""
    if not repo_ids:
        return []
    by_id = repositories_by_id(org)
    return [by_id[rid] for rid in repo_ids if rid in by_id]


def _entry_sections(
    entries: Sequence[_OutlineEntry], chunks: Mapping[int, Chunk], where: SectionLookup
) -> list[DocSection | None]:
    """The record section each outline entry is: the heading section whose span holds the
    entry's first chunk, when its path is the entry's."""
    out: list[DocSection | None] = []
    for e in entries:
        first = chunks.get(e.chunk_idxs[0]) if e.chunk_idxs else None
        hit = where.at(first.char_start) if first is not None else None
        out.append(hit if hit is not None and list(hit.path) == e.path else None)
    return out


async def outline(
    output: KnowledgeOutlineOutput,
    doc: DocumentRow,
    chunks: Sequence[Chunk],
    found: DocumentAnchors,
) -> KnowledgeOutlineOutput:
    """`output` with the anchors of `doc`: each entry's section and anchors, and the
    document's other anchors, warnings and scope, as served to the caller."""
    rec = found.record
    if rec is None:
        return output
    where = SectionLookup(from_record(rec["sections"]))
    repos = _scope_repositories(doc.org, rec["repo_ids"])
    readers = await CodeReaders(doc.org).reads_many(
        {r["code_namespace"] for r in found.rows} | {r.code_namespace for r in repos}
    )
    readable = {cns for cns, ok in readers.items() if ok}
    anchors = served(found.rows, where, readable)
    by_section: dict[str, list[AnchorOut]] = defaultdict(list)
    for a in anchors:
        by_section[a.section_key].append(a)
    placed = _entry_sections(output.sections, {c.idx: c for c in chunks}, where)
    keyed = {s.key for s in placed if s is not None}
    entries = [
        e
        if s is None
        else e.model_copy(
            update={
                "section_key": s.key,
                "address": where.address(s.key),
                "section_sha256": s.text_hash,
                "anchors": by_section.get(s.key, []),
            }
        )
        for e, s in zip(output.sections, placed, strict=True)
    ]
    reads_scope = bool(repos) and all(r.code_namespace in readable for r in repos)
    return output.model_copy(
        update={
            "sections": entries,
            "document_anchors": [a for a in anchors if a.section_key not in keyed],
            "anchor_warnings": warnings_served(
                decode_warnings(rec["anchor_warnings"]), reads_scope=reads_scope
            ),
            "scope_via": rec["scope_via"],
            "repositories": [r.name for r in repos if r.code_namespace in readable],
            "anchors_current": document_parses.is_current(
                rec, content_sha256=doc.content_sha256, version=doc.version
            )
            and rec["parse_version"] >= PARSE_VERSION,
        }
    )
