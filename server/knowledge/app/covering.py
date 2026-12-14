"""`knowledge.covering`: the document sections that describe a file or a symbol of a
repository, nearest first, each with its open mark.

A lookup resolves the repository the caller reads, then reads the anchors on the file's
point ranges of `loom.document_anchors` (a symbol is first resolved on the code index)
in the namespaces of its scope: the trunk code namespace, the session namespace, the
namespaces and collections the caller took up, and the readable ones the request names.
Candidates collapse to one row per section, the nearest anchor kept, before any row is
counted; a row's document must be live, not withheld and, under the Postgres authority,
not deleted at its head. Every row is placed and ordered; only the rows kept are built.
An unknown repository and one the caller cannot read answer alike: no anchor, document
or mark is read, and the take-up read started beside the repository gate is dropped.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from server.code.app import memory_links
from server.code.app.common import repo_relative
from server.code.app.repo_scope import Repository
from server.code.domain import anchor, anchor_globs
from server.code.domain.anchor import Definition
from server.code.domain.index.repo_documents import address_prefix
from server.code.domain.index.repos import RegistryUnread
from server.core import ch_params, pg
from server.core.error_summary import error_summary
from server.core.errors import ValidationError
from server.identity.app import namespace_membership
from server.knowledge.api.models_anchors import CheckStateOut
from server.knowledge.api.models_covering import (
    CoveringAnchor,
    CoveringRow,
    KnowledgeCoveringInput,
    KnowledgeCoveringOutput,
)
from server.knowledge.app import check_state, code_readers, marks_read
from server.knowledge.app.hit_documents import page_rows
from server.knowledge.app.marks_read import Key, ServedDocumentMarks
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.domain import mark_notes, source_fields
from server.knowledge.domain.anchor_check import CheckState
from server.knowledge.domain.anchor_grammar import AnchorKind, Channel
from server.knowledge.domain.covering_rank import (
    CANDIDATES_MAX,
    COVERING_TAKE_UP_MAX,
    DEFINITIONS_READ_MAX,
    SYMBOL_DEFINITIONS_MAX,
    Candidate,
    NotInHook,
    RankClass,
    anchor_order,
    best_per_section,
    enclosing,
    not_in_hook,
    row_order,
)
from server.knowledge.domain.mark_notes import CheckView, ServedMark, WriteMode
from server.knowledge.domain.section_split import SEPARATOR
from server.knowledge.domain.sections import (
    DOCUMENT_KEY,
    PREAMBLE_ADDRESS,
    PREAMBLE_KEY,
    SectionLookup,
)
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.text_owner import TextOwner, text_owner
from server.knowledge.store import document_anchors, pg_documents
from server.knowledge.store.documents import PageDocument
from server.memory.domain.request_repo import current_request_client
from server.memory.domain.use_guidance import document_guidance
from server.observability import degradations

_OP = "knowledge.covering"


@dataclass(frozen=True)
class CoveringScope:
    """The namespaces a lookup reads."""

    code_namespace: str
    hook: frozenset[str]  # trunk + session + taken up: what a coding session's hook reads
    read: tuple[str, ...]  # what this call reads, the hook's first


@dataclass(frozen=True)
class CoveringRowView:
    """What rendering needs of one row."""

    out: CoveringRow
    owner: TextOwner
    served: tuple[ServedMark, ...]  # the open marks that apply to the section
    checks: tuple[CheckView, ...]  # the check views of its repositories
    write_mode: WriteMode
    section_key: str
    glob_rank: int
    body_span: tuple[int, int]  # parse offsets; (0, 0) when unknown
    candidates: tuple[Candidate, ...]  # every candidate of the section, nearest first


@dataclass(frozen=True)
class CoveringAnswer:
    repo: Repository | None
    rows: list[CoveringRowView]  # ordered, cut to the limit
    total: int  # rows before the cut
    checked: CheckState | None
    scope: CoveringScope | None
    files: tuple[str, ...]  # the files looked up


def _dedupe(names: Iterable[str]) -> list[str]:
    return [n for n in dict.fromkeys(names) if n]


async def _cancelled(task: asyncio.Future[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _hook_take_up(org: str, session_namespace: str) -> list[str]:
    """The namespaces besides the session's whose documents the caller took up, the
    first `COVERING_TAKE_UP_MAX` in fan-out order; [] when the read fails. Each cut is
    noted: fewer namespaces are read, never more."""
    try:
        taken = await namespace_membership.taken_up_document_namespaces(org, session_namespace)
    except Exception as e:  # noqa: BLE001 — a failed take-up read narrows the scope to trunk and session, never fails the lookup
        degradations.partial(_OP, "take_up_unread", error_summary(e))
        return []
    if len(taken) > COVERING_TAKE_UP_MAX:
        degradations.partial(_OP, "take_up_capped", str(len(taken)))
    return taken[:COVERING_TAKE_UP_MAX]


async def covering_scope(
    org: str,
    session_namespace: str,
    code_namespace: str,
    extra: Sequence[str],
    *,
    taken: Awaitable[list[str]],
) -> CoveringScope:
    """The hook scope (trunk code namespace, session namespace, the taken-up ones) and
    the read scope (the hook's, then each of `extra` the caller may read: 403 for the
    first it may not). `taken`: the take-up read, which the caller starts before it
    knows the repository."""
    pending = asyncio.ensure_future(taken)
    try:
        explicit = await readable_namespaces(org, session_namespace, list(extra))
    except BaseException:
        await _cancelled(pending)
        raise
    hook = _dedupe([code_namespace, session_namespace, *await pending])
    return CoveringScope(code_namespace, frozenset(hook), tuple(_dedupe([*hook, *explicit])))


async def _readable_repo(org: str, ref: str) -> Repository | None:
    """The repository `ref` names when the caller reads it; None for an unknown or
    unreadable one, and while the registry is unread (noted)."""
    try:
        return await code_readers.readable_repo(org, ref)
    except RegistryUnread as e:
        degradations.partial(_OP, "repo_registry_unread", error_summary(e))
        return None


_Point = tuple[str, str]  # (path, qualified_name): one point range of the anchors' sort key


def _definition_points(d: Definition) -> set[_Point]:
    """Where a section covering definition `d` is anchored: on it, on a name that
    encloses it, on its file, or on a glob bucket of its file."""
    names = [d.qualified_name, *enclosing(d.qualified_name), ""]
    return {(d.path, q) for q in names} | set(anchor_globs.buckets(d.path))


def _fitting(defs: Sequence[Definition]) -> tuple[list[_Point], int]:
    """The points of the leading `defs` that one bound parameter carries
    (`ch_params.FIELD_BYTES`), and how many of `defs` that is."""
    points: set[_Point] = set()
    width = 2  # the list's brackets
    for kept, d in enumerate(defs):
        added = _definition_points(d) - points
        width += sum(map(ch_params.rendered_width, added))
        if width > ch_params.FIELD_BYTES:
            return sorted(points), kept
        points |= added
    return sorted(points), len(defs)


async def _symbol_points(org: str, cns: str, symbol: str) -> tuple[list[_Point], list[str]]:
    """The points and the files of a symbol lookup: the definitions the index holds of
    `symbol` (`path#Name` keeps those of that file), in path order, at most
    `SYMBOL_DEFINITIONS_MAX` and while their points fit one bound parameter. A cut is
    noted, the read's included: the read keeps only definitions of the symbol, so one
    it left out names it."""
    file, _, name = symbol.partition("#") if "#" in symbol else ("", "", symbol)
    file, name = repo_relative(file) if file else "", name.strip()
    if not name:
        return [], []
    defs, cut = await memory_links.symbol_definitions(
        org, cns, name, file=file, limit=DEFINITIONS_READ_MAX
    )
    points, kept = _fitting(defs[:SYMBOL_DEFINITIONS_MAX])
    if cut or kept < len(defs):
        degradations.partial(_OP, "symbol_definitions_capped", str(kept))
    return points, sorted({d.path for d in defs[:kept]})


def _path_points(path: str) -> tuple[list[_Point], list[str]]:
    """The glob buckets of `path` and the file looked up; nothing, noted, for a path whose
    buckets pass one bound parameter (`ch_params.FIELD_BYTES`), such as 45 directories of
    20 characters."""
    points = anchor_globs.buckets(path)
    if not ch_params.fits(points):
        degradations.partial(_OP, "path_buckets_capped", str(len(points)))
        return [], []
    return points, [path]


async def _candidates(
    org: str, cns: str, scope: CoveringScope, *, path: str, symbol: str
) -> tuple[list[Candidate], tuple[str, ...]]:
    if path:
        points, files = _path_points(path)
    else:
        points, files = await _symbol_points(org, cns, symbol)
    if not files:
        return [], ()
    rows = await document_anchors.covering_candidates(
        org,
        cns,
        paths=[path] if path else [],
        points=points,
        files=files,
        scope=scope.read,
        limit=CANDIDATES_MAX + 1,
    )
    if len(rows) > CANDIDATES_MAX:
        degradations.partial(_OP, "anchors_capped", str(CANDIDATES_MAX))
    return [Candidate.of(r) for r in rows[:CANDIDATES_MAX]], tuple(files)


@dataclass(frozen=True)
class _Doc:
    """One live document of the page, read once for every row it holds."""

    row: PageDocument
    marks: ServedDocumentMarks
    owner: TextOwner
    sections: SectionLookup | None  # its parse record, when current for the live text
    section_marks: Mapping[str, ServedMark]  # section key -> the mark its row carries


@dataclass(frozen=True)
class _Page:
    """What one page of covering rows reads beside the anchors."""

    docs: Mapping[Key, _Doc]  # live, not withheld, not deleted at the head
    check: CheckState


async def _deleted_at_head(org: str, docs: Sequence[Key]) -> set[Key]:
    if not pg.enabled():
        return set()  # ClickHouse's row serves
    heads = await pg_documents.serving(org, docs)
    return {k for k, head in heads.items() if head.deleted}


async def _read_page(org: str, repo: Repository, docs: Sequence[Key]) -> _Page:
    rows, deleted, page_marks, checks = await asyncio.gather(
        page_rows(org, docs),
        _deleted_at_head(org, docs),
        marks_read.marks_for(org, docs),
        check_state.check_states(org, [repo.repo_id]),
    )
    served = marks_read.served(page_marks)
    live = {
        key: _doc(r, served[key], page_marks.names)
        for r in rows
        if (key := (r["namespace"], r["source_uri"])) not in deleted
    }
    return _Page(live, checks[repo.repo_id])


def _doc(row: PageDocument, marks: ServedDocumentMarks, names: Mapping[str, str]) -> _Doc:
    idx = marks.trusted(row["content_sha256"], row["version"])
    return _Doc(
        row=row,
        marks=marks,
        owner=_owner(row, names),
        sections=SectionLookup(idx.sections) if idx is not None else None,
        section_marks=_section_marks(marks.marks),
    )


def _owner(row: PageDocument, names: Mapping[str, str]) -> TextOwner:
    link, _ = source_fields.served(row["source_link"], row["source_modified_at"])
    return text_owner(
        source_uri=row["source_uri"],
        tags=row["tags"],
        metadata=json_object(row["metadata"]),
        actor=row["actor"],
        fmt=row["format"],
        ingestion_id="",
        source_link=link or "",
        repo_names=names,
    )


def _section_marks(marks: Iterable[ServedMark]) -> dict[str, ServedMark]:
    """The mark each section's row carries: its code mark (the document level's code
    mark, else its source mark); of two that qualify, the demoting one, then the first."""
    kept: dict[str, ServedMark] = {}
    for m in marks:
        if m.cause == "code" or (m.cause == "source" and m.section_key == DOCUMENT_KEY):
            held = kept.get(m.section_key)
            if held is None or _mark_rank(m) < _mark_rank(held):
                kept[m.section_key] = m
    return kept


def _mark_rank(m: ServedMark) -> tuple[bool, bool]:
    return (m.cause != "code", not m.demotes)


def _section(
    c: Candidate, sections: SectionLookup | None
) -> tuple[str, tuple[str, ...], int, tuple[int, int]]:
    """(address, path, ordinal, body span) of the candidate's section, from the parse
    record when it is current for the live text, else from the anchor row."""
    if c.section_key == DOCUMENT_KEY:
        return "", (), 1, (0, 0)
    if sections is not None and (sec := sections.section(c.section_key)) is not None:
        return sections.address(sec.key), sec.path, sec.ordinal, (sec.start, sec.end)
    if c.section_key == PREAMBLE_KEY:
        return PREAMBLE_ADDRESS, (), 1, (0, 0)
    return SEPARATOR.join(c.section_path), c.section_path, 1, (0, 0)


def _anchor_out(c: Candidate) -> CoveringAnchor:
    symbol = c.kind == "symbol"
    return CoveringAnchor(
        declared=c.declared,
        channel=cast(Channel, c.channel),
        kind=cast(AnchorKind, c.kind),
        path=c.path,
        name=anchor.local_name(c.qualified_name, c.path) if symbol else "",
        start_line=c.start_line if symbol else 0,
        end_line=c.end_line if symbol else 0,
        tracks=c.tracks,
    )


@dataclass(frozen=True)
class _Placed:
    """A row's section, mark and hook reason: what ordering and the hook's cut read. Its
    served shape is built only once the row is kept."""

    c: Candidate
    doc: _Doc
    address: str
    path: tuple[str, ...]
    ordinal: int
    span: tuple[int, int]
    mark: ServedMark | None
    not_in_hook: NotInHook


def _placed(c: Candidate, doc: _Doc, scope: CoveringScope, own_prefix: str, client: str) -> _Placed:
    address, path, ordinal, span = _section(c, doc.sections)
    why = not_in_hook(
        namespace=c.namespace,
        hook_scope=scope.hook,
        own_repository_document=doc.owner.kind == "repository"
        and c.source_uri.startswith(own_prefix),
        repo_path=doc.owner.repo_path,
        client=client,
        kind=c.kind,
        anchor_path=c.path,
    )
    return _Placed(c, doc, address, path, ordinal, span, doc.section_marks.get(c.section_key), why)


def _order(p: _Placed) -> tuple[Any, ...]:
    return row_order(
        rank_class=p.c.rank_class,
        glob_rank=p.c.glob_rank,
        marked=p.mark is not None,
        section_key=p.c.section_key,
        title=p.doc.row["title"],
        namespace=p.c.namespace,
        source_uri=p.c.source_uri,
        section_path=p.path,
        ordinal=p.ordinal,
    )


def _view(p: _Placed, candidates: Sequence[Candidate]) -> CoveringRowView:
    c, doc, row = p.c, p.doc, p.doc.row
    mode = mark_notes.write_mode(doc.owner)
    view = marks_read.section_view_by_key(
        doc.marks, c.section_key, live_sha256=row["content_sha256"], live_version=row["version"]
    )
    out = CoveringRow(
        namespace=c.namespace,
        source_uri=c.source_uri,
        title=row["title"],
        text_owner=doc.owner,
        location=mark_notes.location(
            doc.owner, source_uri=c.source_uri, title=row["title"], section_path=p.path
        ),
        section=p.address,
        section_path=list(p.path),
        section_ordinal=p.ordinal,
        section_sha256=c.section_sha256,
        anchor=_anchor_out(c),
        rank_class=cast(RankClass, c.rank_class),
        mark=marks_read.mark_out(doc.marks, p.mark, owner=doc.owner, mode=mode)
        if p.mark is not None
        else None,
        use_guidance=document_guidance(row["source_class"], code_state=view.code_state),
        in_hook=p.not_in_hook == "",
        not_in_hook=p.not_in_hook,
    )
    return CoveringRowView(
        out=out,
        owner=doc.owner,
        served=view.marks,
        checks=view.checks,
        write_mode=mode,
        section_key=c.section_key,
        glob_rank=c.glob_rank,
        body_span=p.span,
        candidates=tuple(sorted(candidates, key=anchor_order)),
    )


async def _rows(
    org: str,
    repo: Repository,
    scope: CoveringScope,
    cands: Sequence[Candidate],
    *,
    client: str,
    limit: int,
    for_hook: bool,
) -> tuple[list[CoveringRowView], int, CheckState]:
    """The first `limit` rows of the readable sections of `cands` in row order (with
    `for_hook`, of those the file hook offers), how many there are, and the
    repository's check state."""
    grouped: dict[tuple[str, str, str], list[Candidate]] = defaultdict(list)
    for c in cands:
        grouped[(c.namespace, c.source_uri, c.section_key)].append(c)
    best = best_per_section(cands)
    page = await _read_page(org, repo, sorted({(c.namespace, c.source_uri) for c in best}))
    own_prefix = address_prefix(repo.repo_id)
    placed = sorted(
        (
            _placed(c, doc, scope, own_prefix, client)
            for c in best
            if (doc := page.docs.get((c.namespace, c.source_uri))) is not None
        ),
        key=_order,
    )
    if for_hook:
        placed = [p for p in placed if not p.not_in_hook]
    rows = [
        _view(p, grouped[(p.c.namespace, p.c.source_uri, p.c.section_key)]) for p in placed[:limit]
    ]
    return rows, len(placed), page.check


async def covering_rows(
    *,
    org: str,
    session_namespace: str,
    repo: str,
    path: str = "",
    symbol: str = "",
    extra_namespaces: Sequence[str] = (),
    limit: int = 10,
    for_hook: bool = False,
    client_host: str = "",
) -> CoveringAnswer:
    """The sections that cover `path` (from the repository root) or `symbol` of `repo`,
    nearest first, cut to `limit`, with the number before the cut. `for_hook` reads the
    hook scope alone and keeps only the rows the file hook offers. `client_host` is the
    coding-agent client asking ('' for an unknown one: a file either client loads counts
    as loaded)."""
    taken = asyncio.ensure_future(_hook_take_up(org, session_namespace))
    try:
        found = await _readable_repo(org, repo)
    except BaseException:
        await _cancelled(taken)
        raise
    if found is None:
        await _cancelled(taken)
        return CoveringAnswer(None, [], 0, None, None, ())
    extra = () if for_hook else extra_namespaces
    scope = await covering_scope(org, session_namespace, found.code_namespace, extra, taken=taken)
    cands, files = await _candidates(org, found.code_namespace, scope, path=path, symbol=symbol)
    if not cands:
        checks = await check_state.check_states(org, [found.repo_id])
        return CoveringAnswer(found, [], 0, checks[found.repo_id], scope, files)
    rows, total, check = await _rows(
        org, found, scope, cands, client=client_host, limit=limit, for_hook=for_hook
    )
    return CoveringAnswer(found, rows, total, check, scope, files)


def _checked_out(answer: CoveringAnswer, ref: str) -> CheckStateOut:
    repo, state = answer.repo, answer.checked
    if repo is None or state is None:
        unknown = CheckView(
            repo_label=ref,
            state="not_checked",
            reason="unknown",
            checked_commit="",
            lag_s=0,
            error="",
            documents_off=False,
            anchored=False,
            repo_id="",
            readable=False,
        )
        return marks_read.check_out(unknown)
    view = marks_read.check_view(state, repo.code_namespace, readable=True)
    return marks_read.check_out(
        view, name=repo.name, code_namespace=repo.code_namespace, indexed_head=state.indexed_head
    )


async def handle_knowledge_covering(input: KnowledgeCoveringInput) -> KnowledgeCoveringOutput:
    """The sections that describe one file or one symbol of a repository."""
    path, symbol = repo_relative(input.path), input.symbol.strip()
    if bool(path) == bool(symbol):
        raise ValidationError(
            "name exactly one of path and symbol",
            reason="path_or_symbol",
            fields=["path", "symbol"],
        )
    answer = await covering_rows(
        org=input.org,
        session_namespace=input.namespace,
        repo=input.repo,
        path=path,
        symbol=symbol,
        extra_namespaces=input.namespaces,
        limit=input.limit,
        client_host=current_request_client(),
    )
    return KnowledgeCoveringOutput(
        repo=answer.repo.repo_id if answer.repo is not None else input.repo,
        code_namespace=answer.repo.code_namespace if answer.repo is not None else "",
        rows=[v.out for v in answer.rows],
        total=answer.total,
        checked=_checked_out(answer, input.repo),
    )


__all__ = [
    "CoveringAnswer",
    "CoveringRowView",
    "CoveringScope",
    "covering_rows",
    "covering_scope",
    "handle_knowledge_covering",
]
